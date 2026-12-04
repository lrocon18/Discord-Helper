"""Transparent WinDivert TCP redirector + selective frame filter for PT EU.

Redirects only outbound TCP connections to 5.135.35.188:10117 into a local
asyncio stream proxy (0.0.0.0:20117) without DLL injection or affecting other
applications. Strips only:
  - 0x43550006 (188 bytes, validated MAC format at [128:145])
  - 0x6A6A0044 (88 bytes, periodic activity report)
"""

import asyncio
import socket
import struct
import threading
import time

try:
    import pydivert
except Exception:  # pragma: no cover
    pydivert = None

HEADER = struct.Struct("<II")
TARGET_MAC_TYPE = 0x43550006
TARGET_MAC_SIZE = 188
TARGET_MAC_HEADER = HEADER.pack(TARGET_MAC_SIZE, TARGET_MAC_TYPE)

TARGET_R88_TYPE = 0x6A6A0044
TARGET_R88_SIZE = 88
TARGET_R88_HEADER = HEADER.pack(TARGET_R88_SIZE, TARGET_R88_TYPE)

_TARGETS = (
    (TARGET_MAC_SIZE, TARGET_MAC_TYPE, TARGET_MAC_HEADER),
    (TARGET_R88_SIZE, TARGET_R88_TYPE, TARGET_R88_HEADER),
)


class MessageFilter:
    """Stream-safe frame filter removing only 0x43550006 (MAC) and 0x6A6A0044 (88B)."""

    def __init__(self, on_remove=None):
        self.buffer = bytearray()
        self.on_remove = on_remove
        self.removed_mac = 0
        self.removed_88 = 0

    def _find_candidate(self):
        best = None
        for size, msg_type, hdr in _TARGETS:
            idx = self.buffer.find(hdr)
            if idx >= 0 and (best is None or idx < best[0]):
                best = (idx, size, msg_type)
        return best

    def feed(self, data: bytes) -> bytes:
        self.buffer.extend(data)
        output = bytearray()
        while True:
            cand = self._find_candidate()
            if cand is None:
                keep = 0
                for _, _, hdr in _TARGETS:
                    limit = min(len(self.buffer), len(hdr) - 1)
                    for sz in range(1, limit + 1):
                        if self.buffer[-sz:] == hdr[:sz] and sz > keep:
                            keep = sz
                if len(self.buffer) > keep:
                    cutoff = len(self.buffer) - keep
                    output.extend(self.buffer[:cutoff])
                    del self.buffer[:cutoff]
                break
            idx, size, msg_type = cand
            if idx:
                output.extend(self.buffer[:idx])
                del self.buffer[:idx]
            if len(self.buffer) < size:
                break
            frame = self.buffer[:size]
            if msg_type == TARGET_MAC_TYPE:
                hw = bytes(frame[128:145]) if size >= 145 else b""
                parts = hw.split(b"-")
                valid = (
                    len(parts) == 6
                    and all(len(p) == 2 for p in parts)
                    and all(b in b"0123456789ABCDEF" for p in parts for b in p)
                )
                if not valid:
                    output.append(self.buffer[0])
                    del self.buffer[0]
                    continue
            del self.buffer[:size]
            if msg_type == TARGET_MAC_TYPE:
                self.removed_mac += 1
            else:
                self.removed_88 += 1
            if self.on_remove is not None:
                self.on_remove(msg_type)
        return bytes(output)

    def flush_unfiltered(self) -> bytes:
        output = bytes(self.buffer)
        self.buffer.clear()
        return output


class NetGuard:
    """Runs local TCP filter proxy + WinDivert transparent NAT in daemon threads."""

    def __init__(
        self,
        server_ip: str = "5.135.35.188",
        server_port: int = 10117,
        listen_port: int = 20117,
        logger=None,
    ):
        self.server_ip = server_ip
        self.server_port = server_port
        self.listen_port = listen_port
        self._log = logger or (lambda _msg: None)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proxy_ports: set[int] = set()
        self._client_addrs: dict[int, str] = {}

        self._windivert = None
        self._windivert_ok = False
        self._windivert_err = "inicializando"
        self._proxy_ok = False

        self._active_conns = 0
        self._conn_start_ts = 0.0
        self._last_traffic_ts = 0.0
        self._last_mac_ts = 0.0
        self._last_88_ts = 0.0
        self._removed_mac = 0
        self._removed_88 = 0

    def start(self):
        threading.Thread(target=self._run_proxy_thread, daemon=True, name="NetProxy").start()
        threading.Thread(target=self._run_divert_thread, daemon=True, name="NetDivert").start()

    def stop(self):
        self._stop_event.set()
        wd = self._windivert
        if wd is not None:
            try:
                wd.close()
            except Exception:
                pass

    def _on_remove(self, msg_type: int):
        now = time.monotonic()
        with self._lock:
            if msg_type == TARGET_MAC_TYPE:
                self._removed_mac += 1
                self._last_mac_ts = now
            else:
                self._removed_88 += 1
                self._last_88_ts = now

    def get_status(self) -> tuple[str, str]:
        """Returns (level, text) where level in ('ok', 'wait', 'warn', 'err')."""
        now = time.monotonic()
        with self._lock:
            wd_ok = self._windivert_ok
            wd_err = self._windivert_err
            px_ok = self._proxy_ok
            conns = self._active_conns
            c_start = self._conn_start_ts
            last_tx = self._last_traffic_ts
            last_rm = max(self._last_mac_ts, self._last_88_ts)
            n_mac = self._removed_mac
            n_88 = self._removed_88

        if not wd_ok:
            short = "ADMIN?" if "5" in wd_err or "denied" in wd_err.lower() else "DRIVER"
            return ("err", f"TCP: ERRO ({short})")
        if not px_ok:
            return ("wait", "TCP: INICIANDO...")
        if conns <= 0:
            if n_mac > 0 or n_88 > 0:
                return ("wait", f"TCP: DESCONECTADO ({n_mac}M/{n_88}R)")
            return ("wait", "TCP: AGUARDANDO JOGO")

        # Connection is active
        if n_mac > 0 or n_88 > 0:
            if (now - last_tx) <= 15.0 and (now - last_rm) > 45.0:
                return ("warn", "TCP: SEM MATCH (ATUALIZOU?)")
            return ("ok", f"TCP: BLOQUEANDO ({n_mac}M/{n_88}R)")

        if (now - c_start) > 45.0 and (now - last_tx) <= 20.0:
            return ("warn", "TCP: NAO BLOQUEANDO!")
        return ("wait", "TCP: CONECTADO...")

    def _run_proxy_thread(self):
        try:
            asyncio.run(self._proxy_main())
        except Exception as exc:
            self._log(f"[NET] proxy encerrado: {exc}")

    async def _proxy_main(self):
        server = await asyncio.start_server(
            self._handle_client, "0.0.0.0", self.listen_port
        )
        with self._lock:
            self._proxy_ok = True
        self._log(f"[NET] proxy ouvindo em 0.0.0.0:{self.listen_port}")
        async with server:
            while not self._stop_event.is_set():
                await asyncio.sleep(0.5)

    async def _relay(self, reader, writer, msg_filter=None):
        while not self._stop_event.is_set():
            try:
                timeout = 2.0 if msg_filter and msg_filter.buffer else None
                data = await asyncio.wait_for(reader.read(65536), timeout)
            except asyncio.TimeoutError:
                pending = msg_filter.flush_unfiltered()
                if pending:
                    writer.write(pending)
                    await writer.drain()
                continue
            if not data:
                if msg_filter:
                    pending = msg_filter.flush_unfiltered()
                    if pending:
                        writer.write(pending)
                        await writer.drain()
                if writer.can_write_eof():
                    writer.write_eof()
                return
            if msg_filter is not None:
                with self._lock:
                    self._last_traffic_ts = time.monotonic()
                out = msg_filter.feed(data)
            else:
                out = data
            if out:
                writer.write(out)
                await writer.drain()

    async def _handle_client(self, reader, writer):
        remote_writer = None
        tasks = []
        up_sock = None
        up_port = None
        msg_filter = MessageFilter(on_remove=self._on_remove)
        now = time.monotonic()
        with self._lock:
            self._active_conns += 1
            if self._active_conns == 1:
                self._conn_start_ts = now
                self._last_traffic_ts = now
        try:
            loop = asyncio.get_running_loop()
            up_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            up_sock.setblocking(False)
            up_sock.bind(("0.0.0.0", 0))
            up_port = up_sock.getsockname()[1]
            with self._lock:
                self._proxy_ports.add(up_port)
            await asyncio.wait_for(
                loop.sock_connect(up_sock, (self.server_ip, self.server_port)),
                timeout=10.0,
            )
            remote_reader, remote_writer = await asyncio.open_connection(sock=up_sock)
            up_sock = None
            self._log("[NET] conexao 10117 via WinDivert estabelecida")
            tasks = [
                asyncio.create_task(self._relay(reader, remote_writer, msg_filter)),
                asyncio.create_task(self._relay(remote_reader, writer)),
            ]
            await asyncio.gather(*tasks)
        except Exception as exc:
            self._log(f"[NET] conexao encerrada: {exc}")
        finally:
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for s in (writer, remote_writer):
                if s is not None:
                    s.close()
                    try:
                        await s.wait_closed()
                    except OSError:
                        pass
            if up_sock is not None:
                try:
                    up_sock.close()
                except OSError:
                    pass
            with self._lock:
                if up_port is not None:
                    self._proxy_ports.discard(up_port)
                self._active_conns = max(0, self._active_conns - 1)

    def _run_divert_thread(self):
        if pydivert is None:
            with self._lock:
                self._windivert_ok = False
                self._windivert_err = "pydivert ausente"
            self._log("[NET] pydivert nao encontrado")
            return

        flt = (
            f"tcp and ("
            f"(ip.DstAddr == {self.server_ip} and tcp.DstPort == {self.server_port}) "
            f"or tcp.SrcPort == {self.listen_port})"
        )
        try:
            with pydivert.WinDivert(flt) as w:
                self._windivert = w
                with self._lock:
                    self._windivert_ok = True
                    self._windivert_err = ""
                self._log(f"[NET] WinDivert ativo ({self.server_ip}:{self.server_port})")
                for pkt in w:
                    if self._stop_event.is_set():
                        break
                    if (
                        pkt.dst_addr == self.server_ip
                        and pkt.dst_port == self.server_port
                    ):
                        with self._lock:
                            is_proxy = pkt.src_port in self._proxy_ports
                            if not is_proxy:
                                self._client_addrs[pkt.src_port] = pkt.src_addr
                        if is_proxy:
                            w.send(pkt, recalculate_checksum=False)
                            continue
                        pkt.dst_addr = pkt.src_addr
                        pkt.dst_port = self.listen_port
                        pkt.direction = pydivert.Direction.INBOUND
                        w.send(pkt)
                    elif pkt.src_port == self.listen_port:
                        with self._lock:
                            c_addr = self._client_addrs.get(pkt.dst_port)
                        if c_addr is not None:
                            pkt.src_addr = self.server_ip
                            pkt.src_port = self.server_port
                            pkt.direction = pydivert.Direction.INBOUND
                            w.send(pkt)
                        else:
                            w.send(pkt, recalculate_checksum=False)
                    else:
                        w.send(pkt, recalculate_checksum=False)
        except Exception as exc:
            with self._lock:
                self._windivert_ok = False
                self._windivert_err = str(exc)
            self._log(f"[NET] WinDivert falhou: {exc}")
        finally:
            self._windivert = None
