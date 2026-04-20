"""WS-Discovery: allows ONVIF controllers to find this device on the LAN."""
import asyncio
import logging
import socket
import struct
import uuid
import xml.etree.ElementTree as ET

log = logging.getLogger(__name__)

WSDD_MULTICAST_IP = "239.255.255.250"
WSDD_PORT = 3702


class WSDiscovery:
    def __init__(self, get_host, onvif_port: int):
        # get_host is a callable so ProbeMatch responses always use the current IP
        self._get_host = get_host
        self.onvif_port = onvif_port
        self.device_uuid = f"urn:uuid:{uuid.uuid4()}"
        self._transport = None

    async def start(self):
        loop = asyncio.get_event_loop()
        sock = _make_multicast_socket()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: WSDiscoveryProtocol(self._get_host, self.onvif_port, self.device_uuid),
            sock=sock,
        )
        self._transport = transport
        log.info("WS-Discovery listening on %s:%d", WSDD_MULTICAST_IP, WSDD_PORT)

        # Send Hello to announce ourselves
        hello = _build_hello(self._get_host(), self.onvif_port, self.device_uuid)
        try:
            transport.sendto(hello.encode(), (WSDD_MULTICAST_IP, WSDD_PORT))
        except Exception as e:
            log.debug("Hello send error: %s", e)

    def stop(self):
        if self._transport:
            self._transport.close()


class WSDiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, get_host, onvif_port, device_uuid):
        self._get_host = get_host
        self.onvif_port = onvif_port
        self.device_uuid = device_uuid
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        try:
            text = data.decode("utf-8", errors="replace")
            if "Probe" not in text:
                return
            msg_id = _extract_message_id(text)
            response = _build_probe_match(
                self._get_host(), self.onvif_port, self.device_uuid, msg_id
            )
            self.transport.sendto(response.encode(), addr)
            log.debug("ProbeMatch sent to %s", addr)
        except Exception as e:
            log.debug("WS-Discovery error: %s", e)

    def error_received(self, exc):
        log.debug("WS-Discovery socket error: %s", exc)

    def connection_lost(self, exc):
        pass


def _make_multicast_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except AttributeError:
        pass
    sock.bind(("", WSDD_PORT))
    group = struct.pack("4sL", socket.inet_aton(WSDD_MULTICAST_IP), socket.INADDR_ANY)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
    sock.setblocking(False)
    return sock


def _extract_message_id(xml_text: str) -> str:
    try:
        root = ET.fromstring(xml_text)
        ns = {
            "s": "http://www.w3.org/2003/05/soap-envelope",
            "a": "http://schemas.xmlsoap.org/ws/2004/08/addressing",
        }
        el = root.find(".//a:MessageID", ns)
        if el is not None and el.text:
            return el.text
    except Exception:
        pass
    return f"urn:uuid:{uuid.uuid4()}"


def _xaddrs(host: str, port: int) -> str:
    port_str = "" if port == 80 else f":{port}"
    return f"http://{host}{port_str}/onvif/device_service"


def _scopes() -> str:
    return (
        "onvif://www.onvif.org/type/video_encoder "
        "onvif://www.onvif.org/type/ptz "
        "onvif://www.onvif.org/Profile/Streaming"
    )


def _build_hello(host: str, port: int, device_uuid: str) -> str:
    msg_id = f"urn:uuid:{uuid.uuid4()}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope
  xmlns:s="http://www.w3.org/2003/05/soap-envelope"
  xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
  xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
  xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
  <s:Header>
    <a:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Hello</a:Action>
    <a:MessageID>{msg_id}</a:MessageID>
    <a:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</a:To>
    <d:AppSequence InstanceId="1" MessageNumber="1"/>
  </s:Header>
  <s:Body>
    <d:Hello>
      <a:EndpointReference><a:Address>{device_uuid}</a:Address></a:EndpointReference>
      <d:Types>dn:NetworkVideoTransmitter</d:Types>
      <d:Scopes>{_scopes()}</d:Scopes>
      <d:XAddrs>{_xaddrs(host, port)}</d:XAddrs>
      <d:MetadataVersion>1</d:MetadataVersion>
    </d:Hello>
  </s:Body>
</s:Envelope>"""


def _build_probe_match(host: str, port: int, device_uuid: str, relates_to: str) -> str:
    msg_id = f"urn:uuid:{uuid.uuid4()}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope
  xmlns:s="http://www.w3.org/2003/05/soap-envelope"
  xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
  xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
  xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
  <s:Header>
    <a:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches</a:Action>
    <a:MessageID>{msg_id}</a:MessageID>
    <a:RelatesTo>{relates_to}</a:RelatesTo>
    <a:To>http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</a:To>
    <d:AppSequence InstanceId="1" MessageNumber="2"/>
  </s:Header>
  <s:Body>
    <d:ProbeMatches>
      <d:ProbeMatch>
        <a:EndpointReference><a:Address>{device_uuid}</a:Address></a:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>{_scopes()}</d:Scopes>
        <d:XAddrs>{_xaddrs(host, port)}</d:XAddrs>
        <d:MetadataVersion>1</d:MetadataVersion>
      </d:ProbeMatch>
    </d:ProbeMatches>
  </s:Body>
</s:Envelope>"""
