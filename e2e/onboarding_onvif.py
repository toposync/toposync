"""Loopback-only ONVIF discovery and media metadata for the onboarding RTSP fixture."""

import argparse
import json
import select
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape


HOST = "127.0.0.1"
SOAP = "http://www.w3.org/2003/05/soap-envelope"
ADDRESSING = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
DISCOVERY = "http://schemas.xmlsoap.org/ws/2005/04/discovery"
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"


def probe_match(message_id, device_url):
    return f"""<s:Envelope xmlns:s="{SOAP}" xmlns:w="{ADDRESSING}" xmlns:d="{DISCOVERY}"
        xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
      <s:Header>
        <w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>
        <w:RelatesTo>{escape(message_id)}</w:RelatesTo>
        <w:Action>{DISCOVERY}/ProbeMatches</w:Action>
      </s:Header>
      <s:Body><d:ProbeMatches><d:ProbeMatch>
        <w:EndpointReference><w:Address>urn:uuid:306945c5-cc5e-47b6-8b31-651dd8425773</w:Address></w:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>onvif://www.onvif.org/name/TopoCam-01</d:Scopes>
        <d:XAddrs>{device_url}</d:XAddrs>
        <d:MetadataVersion>1</d:MetadataVersion>
      </d:ProbeMatch></d:ProbeMatches></s:Body>
    </s:Envelope>""".encode()


def media_responses(device_url, media_url, rtsp_port, multiple=False):
    # Distinct optical sources. Reuse the local video, never an external camera.
    def stream_profile(token, name):
        return f"""<trt:Profiles token="{token}" fixed="true">
            <tt:Name>{name}</tt:Name>
            <tt:VideoSourceConfiguration token="source-{token}">
              <tt:SourceToken>video-{token}</tt:SourceToken>
            </tt:VideoSourceConfiguration>
            <tt:VideoEncoderConfiguration token="encoder-{token}">
              <tt:Encoding>H264</tt:Encoding>
              <tt:Resolution><tt:Width>1280</tt:Width><tt:Height>720</tt:Height></tt:Resolution>
              <tt:RateControl><tt:FrameRateLimit>15</tt:FrameRateLimit></tt:RateControl>
            </tt:VideoEncoderConfiguration>
          </trt:Profiles>"""

    profiles = stream_profile("main", "HD")
    if multiple:
        profiles += stream_profile("secondary", "HD 2")
    return {
        ("/onvif/device_service", f"{{{DEVICE}}}GetDeviceInformation"): """
          <tds:GetDeviceInformationResponse>
            <tds:Manufacturer>Toposync</tds:Manufacturer><tds:Model>Virtual</tds:Model>
            <tds:FirmwareVersion>1</tds:FirmwareVersion>
          </tds:GetDeviceInformationResponse>""",
        ("/onvif/device_service", f"{{{DEVICE}}}GetServices"): f"""
          <tds:GetServicesResponse>
            <tds:Service><tds:Namespace>{DEVICE}</tds:Namespace><tds:XAddr>{device_url}</tds:XAddr></tds:Service>
            <tds:Service><tds:Namespace>{MEDIA}</tds:Namespace><tds:XAddr>{media_url}</tds:XAddr></tds:Service>
          </tds:GetServicesResponse>""",
        ("/onvif/device_service", f"{{{DEVICE}}}GetCapabilities"): f"""
          <tds:GetCapabilitiesResponse><tds:Capabilities>
            <tt:Media><tt:XAddr>{media_url}</tt:XAddr></tt:Media>
          </tds:Capabilities></tds:GetCapabilitiesResponse>""",
        ("/onvif/media_service", f"{{{MEDIA}}}GetProfiles"):
            f"<trt:GetProfilesResponse>{profiles}</trt:GetProfilesResponse>",
        ("/onvif/media_service", f"{{{MEDIA}}}GetStreamUri"): f"""
          <trt:GetStreamUriResponse><trt:MediaUri>
            <tt:Uri>rtsp://{HOST}:{rtsp_port}/onboarding</tt:Uri>
          </trt:MediaUri></trt:GetStreamUriResponse>""",
    }


class CameraHandler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        pass

    def respond(self, content_type, payload):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        self.respond("application/json", json.dumps(self.server.health).encode())

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                return self.send_error(400)
            envelope = ET.fromstring(self.rfile.read(length))
        except (ValueError, ET.ParseError):
            return self.send_error(400)
        method = envelope.find("./{*}Body/*")
        if method is None:
            return self.send_error(400)
        body = self.server.responses.get((self.path, method.tag))
        if not body:
            return self.send_error(404)
        if method.tag == f"{{{MEDIA}}}GetStreamUri":
            token = method.findtext("{*}ProfileToken")
            if self.server.multiple and token == "secondary":
                body = body.replace("/onboarding</tt:Uri>", "/onboarding?view=2</tt:Uri>")
            elif token != "main":
                return self.send_error(404)
        response = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:tds="{DEVICE}"
            xmlns:trt="{MEDIA}" xmlns:tt="http://www.onvif.org/ver10/schema">
            <s:Body>{body}</s:Body></s:Envelope>"""
        self.respond("application/soap+xml; charset=utf-8", response.encode())


def serve(port, rtsp_port, silent, multiple=False):
    device_url = f"http://{HOST}:{port}/onvif/device_service"
    media_url = f"http://{HOST}:{port}/onvif/media_service"
    health = {"probes": 0, "replies": 0, "first_reply_ms": None}
    first_probe = None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as discovery:
        discovery.bind((HOST, port))
        with ThreadingHTTPServer((HOST, port), CameraHandler) as http:
            http.health = health
            http.multiple = multiple
            http.responses = media_responses(device_url, media_url, rtsp_port, multiple)
            while True:
                readable, _, _ = select.select([http, discovery], [], [])
                if http in readable:
                    http.handle_request()
                if discovery not in readable:
                    continue
                data, sender = discovery.recvfrom(16384)
                if sender[0] != HOST:
                    continue
                try:
                    root = ET.fromstring(data)
                except ET.ParseError:
                    continue
                message_id = root.findtext(f"./{{{SOAP}}}Header/{{{ADDRESSING}}}MessageID")
                if not message_id or root.find(f"./{{{SOAP}}}Body/{{{DISCOVERY}}}Probe") is None:
                    continue
                now = time.monotonic()
                if first_probe is None:
                    first_probe = now
                health["probes"] += 1
                # No deferred reply. Discovery must actually send another Probe.
                if silent or now - first_probe < 3:
                    continue
                discovery.sendto(probe_match(message_id, device_url), sender)
                if not health["replies"]:
                    health["first_reply_ms"] = int((now - first_probe) * 1000)
                health["replies"] += 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=25276)
    parser.add_argument("--rtsp-port", type=int, default=25275)
    parser.add_argument("--silent", action="store_true")
    parser.add_argument("--multiple", action="store_true")
    args = parser.parse_args()
    if not (0 < args.port <= 65535 and 0 < args.rtsp_port <= 65535):
        parser.error("Ports must be between 1 and 65535")
    serve(args.port, args.rtsp_port, args.silent, args.multiple)
