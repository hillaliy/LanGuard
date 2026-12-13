"""A minimal MQTT 3.1.1 broker for tests: connect, subscribe and QoS 1 publish."""

import socketserver
import struct
import threading


def _packet(kind, body):
    length, encoded = len(body), bytearray()
    while True:
        length, digit = divmod(length, 128)
        encoded.append(digit | (128 if length else 0))
        if not length:
            return bytes([kind]) + bytes(encoded) + body


class _Handler(socketserver.StreamRequestHandler):
    def _read(self):
        header = self.rfile.read(1)
        if not header:
            return None, b""
        length, shift = 0, 0
        while True:
            digit = self.rfile.read(1)[0]
            length |= (digit & 127) << shift
            shift += 7
            if not digit & 128:
                return header[0], self.rfile.read(length)

    def handle(self):
        broker = self.server
        while True:
            header, body = self._read()
            if header is None or header >> 4 == 14:  # DISCONNECT
                return
            kind = header >> 4
            if kind == 1:  # CONNECT
                broker.connects.append(body)
                self.wfile.write(_packet(0x20, bytes([0, broker.return_code])))
                broker.client = self
            elif kind == 8:  # SUBSCRIBE
                self.wfile.write(_packet(0x90, body[:2] + b"\x01"))
            elif kind == 3:  # PUBLISH
                size = struct.unpack("!H", body[:2])[0]
                topic = body[2:2 + size].decode()
                payload = body[4 + size:].decode()
                broker.published.append((topic, payload, bool(header & 1)))
                if payload:
                    broker.retained[topic] = payload
                else:
                    broker.retained.pop(topic, None)
                self.wfile.write(_packet(0x40, body[2 + size:4 + size]))
            elif kind == 12:  # PINGREQ
                self.wfile.write(_packet(0xD0, b""))


class FakeBroker(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port=0):
        super().__init__(("127.0.0.1", port), _Handler)
        self.return_code = 0
        self.connects, self.published, self.retained = [], [], {}
        self.client = None
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]

    def send(self, topic, payload):
        body = struct.pack("!H", len(topic)) + topic.encode() + payload.encode()
        self.client.wfile.write(_packet(0x30, body))

    def stop(self):
        self.shutdown()
        self.server_close()
