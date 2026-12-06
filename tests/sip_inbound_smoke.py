"""One standard synthetic SIP call inside the CI gateway's loopback-only namespace."""

import asyncio
import re
import sys
import uuid


async def inbound(media_path):
    connected = asyncio.Event()
    release = asyncio.Event()

    async def accept(reader, writer):
        try:
            prefix = await asyncio.wait_for(reader.readexactly(3), 5)
            if prefix == b"agi":
                await asyncio.wait_for(reader.readuntil(b"\n\n"), 5)
            elif prefix == b"\x01\x00\x10":
                await asyncio.wait_for(reader.readexactly(16), 5)
                connected.set()
                while not release.is_set():
                    writer.write(b"\x10\x01\x40" + bytes(320))
                    await writer.drain()
                    await asyncio.sleep(0.02)
        finally:
            writer.close()
            await writer.wait_closed()

    loop = asyncio.get_running_loop()
    responses = asyncio.Queue()

    class Client(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            responses.put_nowait(data)

    async with await asyncio.start_unix_server(accept, path=media_path):
        client, _ = await loop.create_datagram_endpoint(
            Client, local_addr=("127.0.0.2", 0), remote_addr=("127.0.0.1", 5060)
        )
        try:
            port = client.get_extra_info("sockname")[1]
            call_id = uuid.uuid4().hex
            target = "sip:secretary@127.0.0.1"
            to = f"<{target}>"
            offer = (
                "v=0\r\no=test 1 1 IN IP4 127.0.0.2\r\ns=test\r\nc=IN IP4 127.0.0.2\r\n"
                "t=0 0\r\nm=audio 26000 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
            )

            def send(method, uri, to_header, body=""):
                headers = [
                    f"{method} {uri} SIP/2.0",
                    f"Via: SIP/2.0/UDP 127.0.0.2:{port};branch=z9hG4bK{uuid.uuid4().hex}",
                    "Max-Forwards: 8",
                    f"From: <sip:fixture@127.0.0.2>;tag={call_id[:10]}",
                    f"To: {to_header}",
                    f"Call-ID: {call_id}",
                    f"CSeq: 1 {method}",
                    f"Contact: <sip:fixture@127.0.0.2:{port}>",
                ]
                if body:
                    headers.append("Content-Type: application/sdp")
                headers.append(f"Content-Length: {len(body)}")
                client.sendto(("\r\n".join(headers) + "\r\n\r\n" + body).encode())

            async with asyncio.timeout(12):
                send("INVITE", target, to, offer)
                while True:
                    message = (await responses.get()).decode()
                    status = int(message.split(" ", 2)[1])
                    if status >= 200:
                        assert status == 200, f"Unexpected SIP response {status}"
                        break
                to_header = re.search(r"(?im)^To:\s*([^\r\n]+)", message)[1]
                contact = re.search(r"(?im)^Contact:\s*<([^>]+)>", message)[1]
                send("ACK", contact, to_header)
                await connected.wait()
            async with asyncio.timeout(12):
                call_id = uuid.uuid4().hex
                send("INVITE", target, to, offer)
                while True:
                    reply = (await responses.get()).decode()
                    if f"Call-ID: {call_id}" in reply:
                        code = int(reply.split(" ", 2)[1])
                        if code >= 200:
                            assert code == 486, f"Expected busy before answer, got {code}"
                            break
        finally:
            release.set()
            client.close()


if __name__ == "__main__":
    asyncio.run(inbound(sys.argv[1]))
