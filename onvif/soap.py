"""ONVIF SOAP request handler: Device, Media, and PTZ services."""
import base64
import datetime
import hashlib
import logging
import time
import xml.etree.ElementTree as ET
from typing import Optional

log = logging.getLogger(__name__)

# XML namespace map
NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tptz": "http://www.onvif.org/ver20/ptz/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
    "wsse": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd",
    "wsu": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd",
}

for prefix, uri in NS.items():
    ET.register_namespace(prefix, uri)


class ONVIFHandler:
    def __init__(self, config, camera_manager, rtsp_port: int):
        self.config = config
        self.cam_mgr = camera_manager
        self.rtsp_port = rtsp_port

    def handle(self, body: bytes, soap_action: str = "") -> tuple[str, int]:
        try:
            root = ET.fromstring(body)
        except ET.ParseError as e:
            log.warning("SOAP parse error: %s", e)
            return _fault("env:Sender", "WellFormed", "Malformed XML"), 400

        # Auth check
        if self.config.require_auth:
            error = self._check_auth(root)
            if error:
                return error, 401

        # Find the body action element
        body_el = root.find("{http://www.w3.org/2003/05/soap-envelope}Body")
        if body_el is None:
            return _fault("env:Sender", "WellFormed", "Missing SOAP Body"), 400

        action_el = list(body_el)
        if not action_el:
            return _fault("env:Sender", "WellFormed", "Empty SOAP Body"), 400

        action_el = action_el[0]
        tag = action_el.tag  # {namespace}LocalName

        # Route to handler
        handlers = {
            # Device service
            "GetSystemDateAndTime": self._get_date_time,
            "GetCapabilities": self._get_capabilities,
            "GetDeviceInformation": self._get_device_info,
            "GetScopes": self._get_scopes,
            "GetServices": self._get_services,
            "GetNetworkInterfaces": self._get_network_interfaces,
            "GetDiscoveryMode": self._get_discovery_mode,
            "GetHostname": self._get_hostname,
            "GetUsers": self._get_users,
            # Media service
            "GetProfiles": self._get_profiles,
            "GetProfile": self._get_profile,
            "GetStreamUri": self._get_stream_uri,
            "GetVideoSources": self._get_video_sources,
            "GetVideoEncoderConfigurations": self._get_video_encoder_configs,
            "GetVideoEncoderConfiguration": self._get_video_encoder_config,
            "GetVideoSourceConfigurations": self._get_video_source_configs,
            "GetCompatibleVideoEncoderConfigurations": self._get_compatible_ve_configs,
            "GetSnapshotUri": self._get_snapshot_uri,
            # PTZ service
            "GetNodes": self._get_nodes,
            "GetNode": self._get_node,
            "GetConfigurations": self._get_ptz_configs,
            "GetConfiguration": self._get_ptz_config,
            "GetConfigurationOptions": self._get_ptz_config_options,
            "GetStatus": self._get_status,
            "ContinuousMove": self._continuous_move,
            "RelativeMove": self._relative_move,
            "AbsoluteMove": self._absolute_move,
            "Stop": self._stop,
            "GetPresets": self._get_presets,
            "SetPreset": self._set_preset,
            "GotoPreset": self._goto_preset,
            "RemovePreset": self._remove_preset,
        }

        local_name = tag.split("}")[-1] if "}" in tag else tag
        handler = handlers.get(local_name)
        if handler is None:
            log.debug("Unknown ONVIF action: %s", local_name)
            return _fault("env:Sender", "ActionNotSupported", f"Unknown action: {local_name}"), 400

        try:
            result = handler(action_el)
            return _soap_envelope(result), 200
        except Exception as e:
            log.error("ONVIF handler %s error: %s", local_name, e, exc_info=True)
            return _fault("env:Receiver", "ActionFailed", str(e)), 500

    # ── Auth ──────────────────────────────────────────────────────────────────

    def _check_auth(self, root) -> Optional[str]:
        security = root.find(
            "{http://www.w3.org/2003/05/soap-envelope}Header"
            "/{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}Security"
        )
        if security is None:
            return _fault("env:Sender", "NotAuthorized", "No WS-Security header")
        username_el = security.find(".//{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}Username")
        password_el = security.find(".//{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}Password")
        nonce_el = security.find(".//{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}Nonce")
        created_el = security.find(".//{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd}Created")
        if username_el is None or password_el is None:
            return _fault("env:Sender", "NotAuthorized", "Missing credentials")
        username = username_el.text or ""
        password = password_el.text or ""
        pw_type = password_el.get("Type", "")
        if username != self.config.username:
            return _fault("env:Sender", "NotAuthorized", "Invalid credentials")
        if "PasswordDigest" in pw_type and nonce_el is not None and created_el is not None:
            nonce_b64 = nonce_el.text or ""
            created = created_el.text or ""
            nonce_bytes = base64.b64decode(nonce_b64)
            expected = base64.b64encode(
                hashlib.sha1(nonce_bytes + created.encode() + self.config.password.encode()).digest()
            ).decode()
            if password != expected:
                return _fault("env:Sender", "NotAuthorized", "Invalid credentials")
        elif "PasswordText" in pw_type or pw_type == "":
            if password != self.config.password:
                return _fault("env:Sender", "NotAuthorized", "Invalid credentials")
        return None

    # ── Device service handlers ───────────────────────────────────────────────

    def _get_date_time(self, el) -> str:
        now = datetime.datetime.utcnow()
        return f"""<tds:GetSystemDateAndTimeResponse>
  <tds:SystemDateAndTime>
    <tt:DateTimeType>NTP</tt:DateTimeType>
    <tt:DaylightSavings>false</tt:DaylightSavings>
    <tt:TimeZone><tt:TZ>UTC</tt:TZ></tt:TimeZone>
    <tt:UTCDateTime>
      <tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute><tt:Second>{now.second}</tt:Second></tt:Time>
      <tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>
    </tt:UTCDateTime>
  </tds:SystemDateAndTime>
</tds:GetSystemDateAndTimeResponse>"""

    def _get_capabilities(self, el) -> str:
        host = self.config.get_host()
        port = self.config.onvif_port
        port_str = "" if port == 80 else f":{port}"
        base = f"http://{host}{port_str}"
        return f"""<tds:GetCapabilitiesResponse>
  <tds:Capabilities>
    <tt:Analytics>
      <tt:XAddr>{base}/onvif/analytics_service</tt:XAddr>
      <tt:RuleSupport>false</tt:RuleSupport>
      <tt:AnalyticsModuleSupport>false</tt:AnalyticsModuleSupport>
    </tt:Analytics>
    <tt:Device>
      <tt:XAddr>{base}/onvif/device_service</tt:XAddr>
      <tt:Network>
        <tt:IPFilter>false</tt:IPFilter>
        <tt:ZeroConfiguration>false</tt:ZeroConfiguration>
        <tt:IPVersion6>false</tt:IPVersion6>
        <tt:DynDNS>false</tt:DynDNS>
      </tt:Network>
      <tt:System>
        <tt:DiscoveryResolve>false</tt:DiscoveryResolve>
        <tt:DiscoveryBye>false</tt:DiscoveryBye>
        <tt:RemoteDiscovery>false</tt:RemoteDiscovery>
        <tt:SystemBackup>false</tt:SystemBackup>
        <tt:SystemLogging>false</tt:SystemLogging>
        <tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>
      </tt:System>
      <tt:IO><tt:InputConnectors>0</tt:InputConnectors><tt:RelayOutputs>0</tt:RelayOutputs></tt:IO>
      <tt:Security>
        <tt:TLS1.2>false</tt:TLS1.2>
        <tt:OnboardKeyGeneration>false</tt:OnboardKeyGeneration>
        <tt:AccessPolicyConfig>false</tt:AccessPolicyConfig>
        <tt:X.509Token>false</tt:X.509Token>
        <tt:SAMLToken>false</tt:SAMLToken>
        <tt:KerberosToken>false</tt:KerberosToken>
        <tt:RELToken>false</tt:RELToken>
      </tt:Security>
    </tt:Device>
    <tt:Events>
      <tt:XAddr>{base}/onvif/events_service</tt:XAddr>
      <tt:WSSubscriptionPolicySupport>false</tt:WSSubscriptionPolicySupport>
      <tt:WSPullPointSupport>false</tt:WSPullPointSupport>
    </tt:Events>
    <tt:Imaging>
      <tt:XAddr>{base}/onvif/imaging_service</tt:XAddr>
    </tt:Imaging>
    <tt:Media>
      <tt:XAddr>{base}/onvif/media_service</tt:XAddr>
      <tt:StreamingCapabilities>
        <tt:RTPMulticast>false</tt:RTPMulticast>
        <tt:RTP_TCP>true</tt:RTP_TCP>
        <tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>
      </tt:StreamingCapabilities>
    </tt:Media>
    <tt:PTZ>
      <tt:XAddr>{base}/onvif/ptz_service</tt:XAddr>
    </tt:PTZ>
  </tds:Capabilities>
</tds:GetCapabilitiesResponse>"""

    def _get_device_info(self, el) -> str:
        return """<tds:GetDeviceInformationResponse>
  <tds:Manufacturer>OpenPTZ</tds:Manufacturer>
  <tds:Model>PTZ-USB-Server</tds:Model>
  <tds:FirmwareVersion>1.0.0</tds:FirmwareVersion>
  <tds:SerialNumber>0000001</tds:SerialNumber>
  <tds:HardwareId>RaspberryPi</tds:HardwareId>
</tds:GetDeviceInformationResponse>"""

    def _get_scopes(self, el) -> str:
        return """<tds:GetScopesResponse>
  <tds:Scopes>
    <tt:ScopeDef>Fixed</tt:ScopeDef>
    <tt:ScopeItem>onvif://www.onvif.org/type/video_encoder</tt:ScopeItem>
  </tds:Scopes>
  <tds:Scopes>
    <tt:ScopeDef>Fixed</tt:ScopeDef>
    <tt:ScopeItem>onvif://www.onvif.org/type/ptz</tt:ScopeItem>
  </tds:Scopes>
  <tds:Scopes>
    <tt:ScopeDef>Fixed</tt:ScopeDef>
    <tt:ScopeItem>onvif://www.onvif.org/Profile/Streaming</tt:ScopeItem>
  </tds:Scopes>
</tds:GetScopesResponse>"""

    def _get_services(self, el) -> str:
        host = self.config.get_host()
        port = self.config.onvif_port
        port_str = "" if port == 80 else f":{port}"
        base = f"http://{host}{port_str}"
        return f"""<tds:GetServicesResponse>
  <tds:Service>
    <tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
    <tds:XAddr>{base}/onvif/device_service</tds:XAddr>
    <tds:Version><tt:Major>2</tt:Major><tt:Minor>60</tt:Minor></tds:Version>
  </tds:Service>
  <tds:Service>
    <tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
    <tds:XAddr>{base}/onvif/media_service</tds:XAddr>
    <tds:Version><tt:Major>2</tt:Major><tt:Minor>60</tt:Minor></tds:Version>
  </tds:Service>
  <tds:Service>
    <tds:Namespace>http://www.onvif.org/ver20/ptz/wsdl</tds:Namespace>
    <tds:XAddr>{base}/onvif/ptz_service</tds:XAddr>
    <tds:Version><tt:Major>2</tt:Major><tt:Minor>60</tt:Minor></tds:Version>
  </tds:Service>
</tds:GetServicesResponse>"""

    def _get_network_interfaces(self, el) -> str:
        host = self.config.get_host()
        return f"""<tds:GetNetworkInterfacesResponse>
  <tds:NetworkInterfaces token="eth0">
    <tt:Enabled>true</tt:Enabled>
    <tt:IPv4>
      <tt:Enabled>true</tt:Enabled>
      <tt:Config>
        <tt:Manual><tt:Address>{host}</tt:Address><tt:PrefixLength>24</tt:PrefixLength></tt:Manual>
        <tt:DHCP>true</tt:DHCP>
      </tt:Config>
    </tt:IPv4>
  </tds:NetworkInterfaces>
</tds:GetNetworkInterfacesResponse>"""

    def _get_discovery_mode(self, el) -> str:
        return """<tds:GetDiscoveryModeResponse>
  <tds:DiscoveryMode>Discoverable</tds:DiscoveryMode>
</tds:GetDiscoveryModeResponse>"""

    def _get_hostname(self, el) -> str:
        import socket
        return f"""<tds:GetHostnameResponse>
  <tds:HostnameInformation>
    <tt:FromDHCP>false</tt:FromDHCP>
    <tt:Name>{socket.gethostname()}</tt:Name>
  </tds:HostnameInformation>
</tds:GetHostnameResponse>"""

    def _get_users(self, el) -> str:
        return f"""<tds:GetUsersResponse>
  <tds:User>
    <tt:Username>{self.config.username}</tt:Username>
    <tt:UserLevel>Administrator</tt:UserLevel>
  </tds:User>
</tds:GetUsersResponse>"""

    # ── Media service handlers ────────────────────────────────────────────────

    def _profile_xml(self, cam) -> str:
        return f"""<trt:Profiles token="{cam.id}" fixed="true">
  <tt:Name>{cam.name}</tt:Name>
  <tt:VideoSourceConfiguration token="vsc_{cam.id}">
    <tt:Name>VideoSource_{cam.id}</tt:Name>
    <tt:UseCount>1</tt:UseCount>
    <tt:SourceToken>{cam.id}</tt:SourceToken>
    <tt:Bounds x="0" y="0" width="{cam.width}" height="{cam.height}"/>
  </tt:VideoSourceConfiguration>
  <tt:VideoEncoderConfiguration token="vec_{cam.id}">
    <tt:Name>Encoder_{cam.id}</tt:Name>
    <tt:UseCount>1</tt:UseCount>
    <tt:Encoding>H264</tt:Encoding>
    <tt:Resolution><tt:Width>{cam.width}</tt:Width><tt:Height>{cam.height}</tt:Height></tt:Resolution>
    <tt:Quality>5</tt:Quality>
    <tt:RateControl>
      <tt:FrameRateLimit>{cam.framerate}</tt:FrameRateLimit>
      <tt:EncodingInterval>1</tt:EncodingInterval>
      <tt:BitrateLimit>{cam.bitrate}</tt:BitrateLimit>
    </tt:RateControl>
    <tt:H264>
      <tt:GovLength>{cam.framerate}</tt:GovLength>
      <tt:H264Profile>Baseline</tt:H264Profile>
    </tt:H264>
    <tt:Multicast>
      <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
      <tt:Port>0</tt:Port><tt:TTL>0</tt:TTL><tt:AutoStart>false</tt:AutoStart>
    </tt:Multicast>
    <tt:SessionTimeout>PT1M</tt:SessionTimeout>
  </tt:VideoEncoderConfiguration>
  <tt:PTZConfiguration token="ptz_{cam.id}">
    <tt:Name>PTZ_{cam.id}</tt:Name>
    <tt:UseCount>1</tt:UseCount>
    <tt:NodeToken>ptznode_{cam.id}</tt:NodeToken>
    <tt:DefaultAbsolutePantiltPositionSpace>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:DefaultAbsolutePantiltPositionSpace>
    <tt:DefaultAbsoluteZoomPositionSpace>http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace</tt:DefaultAbsoluteZoomPositionSpace>
    <tt:DefaultRelativePanTiltTranslationSpace>http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace</tt:DefaultRelativePanTiltTranslationSpace>
    <tt:DefaultRelativeZoomTranslationSpace>http://www.onvif.org/ver10/tptz/ZoomSpaces/TranslationGenericSpace</tt:DefaultRelativeZoomTranslationSpace>
    <tt:DefaultContinuousPanTiltVelocitySpace>http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace</tt:DefaultContinuousPanTiltVelocitySpace>
    <tt:DefaultContinuousZoomVelocitySpace>http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace</tt:DefaultContinuousZoomVelocitySpace>
    <tt:DefaultPTZSpeed>
      <tt:PanTilt x="0.1" y="0.1" space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"/>
      <tt:Zoom x="0.1" space="http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace"/>
    </tt:DefaultPTZSpeed>
    <tt:DefaultPTZTimeout>PT5S</tt:DefaultPTZTimeout>
    <tt:PanTiltLimits>
      <tt:Range>
        <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:URI>
        <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
        <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
      </tt:Range>
    </tt:PanTiltLimits>
    <tt:ZoomLimits>
      <tt:Range>
        <tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace</tt:URI>
        <tt:XRange><tt:Min>0</tt:Min><tt:Max>1</tt:Max></tt:XRange>
      </tt:Range>
    </tt:ZoomLimits>
  </tt:PTZConfiguration>
</trt:Profiles>"""

    def _get_profiles(self, el) -> str:
        profiles = "\n".join(self._profile_xml(cam) for cam in self.config.cameras)
        return f"<trt:GetProfilesResponse>\n{profiles}\n</trt:GetProfilesResponse>"

    def _get_profile(self, el) -> str:
        token = _child_text(el, "ProfileToken") or _child_text(el, "Token")
        cam = self.cam_mgr.get_camera(token or "")
        if not cam:
            cam = self.config.cameras[0] if self.config.cameras else None
        if not cam:
            return "<trt:GetProfileResponse/>"
        return f"<trt:GetProfileResponse>\n{self._profile_xml(cam)}\n</trt:GetProfileResponse>"

    def _get_stream_uri(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam = self.cam_mgr.get_camera(token or "") if token else None
        if not cam and self.config.cameras:
            cam = self.config.cameras[0]
        if not cam:
            return _fault("env:Receiver", "ActionFailed", "No cameras")
        if not self.cam_mgr.is_streaming(cam.id):
            asyncio.ensure_future(self.cam_mgr.start_stream(cam.id))
        host = self.config.get_host()
        rtsp_port_str = "" if self.rtsp_port == 554 else f":{self.rtsp_port}"
        uri = f"rtsp://{host}{rtsp_port_str}/camera/{cam.id}"
        return f"""<trt:GetStreamUriResponse>
  <trt:MediaUri>
    <tt:Uri>{uri}</tt:Uri>
    <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
    <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
    <tt:Timeout>PT60S</tt:Timeout>
  </trt:MediaUri>
</trt:GetStreamUriResponse>"""

    def _get_snapshot_uri(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam = self.cam_mgr.get_camera(token or "") if token else None
        if not cam and self.config.cameras:
            cam = self.config.cameras[0]
        if not cam:
            return "<trt:GetSnapshotUriResponse/>"
        host = self.config.get_host()
        port = self.config.onvif_port
        port_str = "" if port == 80 else f":{port}"
        uri = f"http://{host}{port_str}/camera/{cam.id}/snapshot"
        return f"""<trt:GetSnapshotUriResponse>
  <trt:MediaUri>
    <tt:Uri>{uri}</tt:Uri>
    <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
    <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
    <tt:Timeout>PT60S</tt:Timeout>
  </trt:MediaUri>
</trt:GetSnapshotUriResponse>"""

    def _get_video_sources(self, el) -> str:
        sources = ""
        for cam in self.config.cameras:
            sources += f"""<trt:VideoSources token="{cam.id}">
  <tt:Framerate>{cam.framerate}</tt:Framerate>
  <tt:Resolution><tt:Width>{cam.width}</tt:Width><tt:Height>{cam.height}</tt:Height></tt:Resolution>
</trt:VideoSources>
"""
        return f"<trt:GetVideoSourcesResponse>\n{sources}</trt:GetVideoSourcesResponse>"

    def _get_video_encoder_configs(self, el) -> str:
        configs = ""
        for cam in self.config.cameras:
            configs += f"""<trt:Configurations token="vec_{cam.id}">
  <tt:Name>Encoder_{cam.id}</tt:Name>
  <tt:UseCount>1</tt:UseCount>
  <tt:Encoding>H264</tt:Encoding>
  <tt:Resolution><tt:Width>{cam.width}</tt:Width><tt:Height>{cam.height}</tt:Height></tt:Resolution>
  <tt:Quality>5</tt:Quality>
  <tt:RateControl>
    <tt:FrameRateLimit>{cam.framerate}</tt:FrameRateLimit>
    <tt:EncodingInterval>1</tt:EncodingInterval>
    <tt:BitrateLimit>{cam.bitrate}</tt:BitrateLimit>
  </tt:RateControl>
  <tt:H264><tt:GovLength>{cam.framerate}</tt:GovLength><tt:H264Profile>Baseline</tt:H264Profile></tt:H264>
</trt:Configurations>
"""
        return f"<trt:GetVideoEncoderConfigurationsResponse>\n{configs}</trt:GetVideoEncoderConfigurationsResponse>"

    def _get_video_encoder_config(self, el) -> str:
        token = _child_text(el, "ConfigurationToken")
        cam_id = token.replace("vec_", "") if token else ""
        cam = self.cam_mgr.get_camera(cam_id) or (self.config.cameras[0] if self.config.cameras else None)
        if not cam:
            return "<trt:GetVideoEncoderConfigurationResponse/>"
        return f"""<trt:GetVideoEncoderConfigurationResponse>
  <trt:Configuration token="vec_{cam.id}">
    <tt:Name>Encoder_{cam.id}</tt:Name>
    <tt:UseCount>1</tt:UseCount>
    <tt:Encoding>H264</tt:Encoding>
    <tt:Resolution><tt:Width>{cam.width}</tt:Width><tt:Height>{cam.height}</tt:Height></tt:Resolution>
    <tt:Quality>5</tt:Quality>
    <tt:RateControl>
      <tt:FrameRateLimit>{cam.framerate}</tt:FrameRateLimit>
      <tt:EncodingInterval>1</tt:EncodingInterval>
      <tt:BitrateLimit>{cam.bitrate}</tt:BitrateLimit>
    </tt:RateControl>
    <tt:H264><tt:GovLength>{cam.framerate}</tt:GovLength><tt:H264Profile>Baseline</tt:H264Profile></tt:H264>
  </trt:Configuration>
</trt:GetVideoEncoderConfigurationResponse>"""

    def _get_video_source_configs(self, el) -> str:
        configs = ""
        for cam in self.config.cameras:
            configs += f"""<trt:Configurations token="vsc_{cam.id}">
  <tt:Name>VideoSource_{cam.id}</tt:Name>
  <tt:UseCount>1</tt:UseCount>
  <tt:SourceToken>{cam.id}</tt:SourceToken>
  <tt:Bounds x="0" y="0" width="{cam.width}" height="{cam.height}"/>
</trt:Configurations>
"""
        return f"<trt:GetVideoSourceConfigurationsResponse>\n{configs}</trt:GetVideoSourceConfigurationsResponse>"

    def _get_compatible_ve_configs(self, el) -> str:
        return self._get_video_encoder_configs(el).replace(
            "GetVideoEncoderConfigurations", "GetCompatibleVideoEncoderConfigurations"
        )

    # ── PTZ service handlers ──────────────────────────────────────────────────

    def _ptz_node_xml(self, cam) -> str:
        return f"""<tptz:PTZNode token="ptznode_{cam.id}" FixedHomePosition="false">
  <tt:Name>PTZNode_{cam.id}</tt:Name>
  <tt:SupportedPTZSpaces>
    <tt:AbsolutePanTiltPositionSpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:URI>
      <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
      <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
    </tt:AbsolutePanTiltPositionSpace>
    <tt:AbsoluteZoomPositionSpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace</tt:URI>
      <tt:XRange><tt:Min>0</tt:Min><tt:Max>1</tt:Max></tt:XRange>
    </tt:AbsoluteZoomPositionSpace>
    <tt:RelativePanTiltTranslationSpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace</tt:URI>
      <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
      <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
    </tt:RelativePanTiltTranslationSpace>
    <tt:RelativeZoomTranslationSpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/TranslationGenericSpace</tt:URI>
      <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
    </tt:RelativeZoomTranslationSpace>
    <tt:ContinuousPanTiltVelocitySpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace</tt:URI>
      <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
      <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
    </tt:ContinuousPanTiltVelocitySpace>
    <tt:ContinuousZoomVelocitySpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace</tt:URI>
      <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
    </tt:ContinuousZoomVelocitySpace>
  </tt:SupportedPTZSpaces>
  <tt:MaximumNumberOfPresets>128</tt:MaximumNumberOfPresets>
  <tt:HomeSupported>false</tt:HomeSupported>
</tptz:PTZNode>"""

    def _get_nodes(self, el) -> str:
        nodes = "\n".join(self._ptz_node_xml(cam) for cam in self.config.cameras)
        return f"<tptz:GetNodesResponse>\n{nodes}\n</tptz:GetNodesResponse>"

    def _get_node(self, el) -> str:
        token = _child_text(el, "NodeToken")
        cam_id = token.replace("ptznode_", "") if token else ""
        cam = self.cam_mgr.get_camera(cam_id) or (self.config.cameras[0] if self.config.cameras else None)
        if not cam:
            return "<tptz:GetNodeResponse/>"
        return f"<tptz:GetNodeResponse>\n{self._ptz_node_xml(cam)}\n</tptz:GetNodeResponse>"

    def _get_ptz_configs(self, el) -> str:
        configs = ""
        for cam in self.config.cameras:
            configs += f"""<tptz:PTZConfiguration token="ptz_{cam.id}">
  <tt:Name>PTZ_{cam.id}</tt:Name>
  <tt:UseCount>1</tt:UseCount>
  <tt:NodeToken>ptznode_{cam.id}</tt:NodeToken>
  <tt:DefaultPTZTimeout>PT5S</tt:DefaultPTZTimeout>
</tptz:PTZConfiguration>
"""
        return f"<tptz:GetConfigurationsResponse>\n{configs}</tptz:GetConfigurationsResponse>"

    def _get_ptz_config(self, el) -> str:
        return self._get_ptz_configs(el).replace("GetConfigurations", "GetConfiguration")

    def _get_ptz_config_options(self, el) -> str:
        return """<tptz:GetConfigurationOptionsResponse>
  <tptz:PTZConfigurationOptions>
    <tt:Spaces>
      <tt:AbsolutePanTiltPositionSpace>
        <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace</tt:URI>
        <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
        <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
      </tt:AbsolutePanTiltPositionSpace>
      <tt:ContinuousPanTiltVelocitySpace>
        <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace</tt:URI>
        <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
        <tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>
      </tt:ContinuousPanTiltVelocitySpace>
    </tt:Spaces>
    <tt:PTZTimeout><tt:Min>PT0S</tt:Min><tt:Max>PT60S</tt:Max></tt:PTZTimeout>
  </tptz:PTZConfigurationOptions>
</tptz:GetConfigurationOptionsResponse>"""

    def _get_status(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        state = self.cam_mgr.ptz_state(cam_id)
        zoom = self.cam_mgr.get_zoom_normalized(cam_id)
        pan_status = "MOVING" if state.moving_pan else "IDLE"
        tilt_status = "MOVING" if state.moving_tilt else "IDLE"
        zoom_status = "MOVING" if state.moving_zoom else "IDLE"
        now = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"""<tptz:GetStatusResponse>
  <tptz:PTZStatus>
    <tt:Position>
      <tt:PanTilt x="{state.pan:.3f}" y="{state.tilt:.3f}"
        space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"/>
      <tt:Zoom x="{zoom:.3f}"
        space="http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace"/>
    </tt:Position>
    <tt:MoveStatus>
      <tt:PanTilt>{pan_status if pan_status == tilt_status else "MOVING"}</tt:PanTilt>
      <tt:Zoom>{zoom_status}</tt:Zoom>
    </tt:MoveStatus>
    <tt:UtcTime>{now}</tt:UtcTime>
  </tptz:PTZStatus>
</tptz:GetStatusResponse>"""

    def _continuous_move(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        velocity = _find_local(el, "Velocity")
        pan = tilt = zoom = 0.0
        if velocity is not None:
            pt = _find_local(velocity, "PanTilt")
            z = _find_local(velocity, "Zoom")
            if pt is not None:
                pan = float(pt.get("x", 0))
                tilt = float(pt.get("y", 0))
            if z is not None:
                zoom = float(z.get("x", 0))
        self.cam_mgr.continuous_move(cam_id, pan, tilt, zoom)
        # Handle timeout
        timeout_el = _find_local(el, "Timeout")
        if timeout_el is not None and timeout_el.text:
            secs = _parse_duration(timeout_el.text)
            if secs > 0:
                loop = asyncio.get_event_loop() if hasattr(asyncio, 'get_event_loop') else None
                if loop:
                    loop.call_later(secs, self.cam_mgr.stop_move, cam_id, True, True)
        return "<tptz:ContinuousMoveResponse/>"

    def _relative_move(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        translation = _find_local(el, "Translation")
        pan = tilt = zoom = 0.0
        if translation is not None:
            pt = _find_local(translation, "PanTilt")
            z = _find_local(translation, "Zoom")
            if pt is not None:
                pan = float(pt.get("x", 0))
                tilt = float(pt.get("y", 0))
            if z is not None:
                zoom = float(z.get("x", 0))
        self.cam_mgr.relative_move(cam_id, pan, tilt, zoom)
        return "<tptz:RelativeMoveResponse/>"

    def _absolute_move(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        position = _find_local(el, "Position")
        pan = tilt = zoom = None
        if position is not None:
            pt = _find_local(position, "PanTilt")
            z = _find_local(position, "Zoom")
            if pt is not None:
                pan = float(pt.get("x", 0))
                tilt = float(pt.get("y", 0))
            if z is not None:
                zoom = float(z.get("x", 0))
        self.cam_mgr.absolute_move(cam_id, pan, tilt, zoom)
        return "<tptz:AbsoluteMoveResponse/>"

    def _stop(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        do_pt = _child_text(el, "PanTilt") != "false"
        do_zoom = _child_text(el, "Zoom") != "false"
        self.cam_mgr.stop_move(cam_id, pan_tilt=do_pt, zoom=do_zoom)
        return "<tptz:StopResponse/>"

    def _get_presets(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        presets = self.cam_mgr.get_presets(cam_id)
        items = ""
        for pt, p in presets.items():
            items += f"""<tptz:Preset token="{pt}">
  <tt:Name>{p['name']}</tt:Name>
  <tt:PTZPosition>
    <tt:PanTilt x="{p['pan']:.3f}" y="{p['tilt']:.3f}" space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"/>
    <tt:Zoom x="{p['zoom']:.3f}" space="http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace"/>
  </tt:PTZPosition>
</tptz:Preset>
"""
        return f"<tptz:GetPresetsResponse>\n{items}</tptz:GetPresetsResponse>"

    def _set_preset(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        preset_token = _child_text(el, "PresetToken") or ""
        preset_name = _child_text(el, "PresetName") or ""
        new_token = self.cam_mgr.set_preset(cam_id, name=preset_name, token=preset_token)
        return f"<tptz:SetPresetResponse><tptz:PresetToken>{new_token}</tptz:PresetToken></tptz:SetPresetResponse>"

    def _goto_preset(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        preset_token = _child_text(el, "PresetToken") or ""
        self.cam_mgr.goto_preset(cam_id, preset_token)
        return "<tptz:GotoPresetResponse/>"

    def _remove_preset(self, el) -> str:
        token = _child_text(el, "ProfileToken")
        cam_id = token or (self.config.cameras[0].id if self.config.cameras else "cam0")
        preset_token = _child_text(el, "PresetToken") or ""
        self.cam_mgr.remove_preset(cam_id, preset_token)
        return "<tptz:RemovePresetResponse/>"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _child_text(el, tag: str) -> Optional[str]:
    """Find child by local name (ignoring namespace)."""
    for child in el:
        local = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if local == tag:
            return child.text
    return None


def _find_local(el, local_name: str):
    """Find first descendant (or self) with given local name, ignoring namespace."""
    for child in el.iter():
        local = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if local == local_name:
            return child
    return None


def _parse_duration(iso: str) -> float:
    """Parse ISO 8601 duration like PT5S -> 5.0"""
    import re
    m = re.match(r"PT?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", iso.upper())
    if not m:
        return 0.0
    h = float(m.group(1) or 0)
    mins = float(m.group(2) or 0)
    s = float(m.group(3) or 0)
    return h * 3600 + mins * 60 + s


def _soap_envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope '
        'xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
        'xmlns:tt="http://www.onvif.org/ver10/schema">'
        "<s:Body>"
        f"{body}"
        "</s:Body>"
        "</s:Envelope>"
    )


def _fault(code: str, subcode: str, reason: str) -> str:
    return _soap_envelope(
        f"""<s:Fault>
  <s:Code><s:Value>{code}</s:Value><s:Subcode><s:Value>{subcode}</s:Value></s:Subcode></s:Code>
  <s:Reason><s:Text xml:lang="en">{reason}</s:Text></s:Reason>
</s:Fault>"""
    )


import asyncio  # noqa: E402 - needed for call_later in handlers
