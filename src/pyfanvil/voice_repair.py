"""Reviewed internal-line and headset repairs for X-series phones.

The firmware can clear omitted SIP settings on Apply. Replay the proven selected
line with its actual PBX password, never the masked password from HTML.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from .webconfig import (
    _SIP_ANCHOR,
    OccupiedSipAccountError,
    _FormFields,
    _LegacyLineSelect,
    _sip_account_from_html,
    build_replay_body,
)


def _require_identity(client, expected_mac: str):
    identity = client.identify()

    def canonical(value):
        return re.sub(r"[:-]", "", value or "").casefold()

    if not expected_mac or canonical(identity.mac) != canonical(expected_mac):
        raise ValueError("Fanvil hardware identity does not match the expected MAC")
    if not identity.is_fanvil:
        raise ValueError("Hardware is not confirmed as Fanvil")
    return identity


def repair_internal_line(
    client,
    *,
    expected_mac,
    extension,
    server,
    port,
    password,
    allowed_existing_registrars=(),
    force_registration=False,
):
    """Repair an existing/empty internal line 2, retaining the independent carrier."""
    if not extension or not server or not password or not str(port).isdigit():
        raise ValueError("A complete recorded internal SIP account is required")
    _require_identity(client, expected_mac)
    carrier = client.read_sip(account=1)
    if extension in {carrier.ext, carrier.phone_number}:
        raise OccupiedSipAccountError("The internal extension is present on line 1")
    html = client._select_sip_account_page(2)
    current = _sip_account_from_html(html)
    identities = {value for value in (current.ext, current.phone_number) if value}
    if identities and identities != {extension}:
        raise OccupiedSipAccountError("Line 2 contains another SIP identity")
    if current.primary and current.primary not in {server, *allowed_existing_registrars}:
        raise OccupiedSipAccountError("Line 2 registrar differs from the approved route")
    if not identities and current.primary:
        raise OccupiedSipAccountError("Line 2 has an unrecognized registrar without an identity")
    if (
        not force_registration
        and current.ext == current.phone_number == extension
        and current.primary == server
        and current.primary_port == str(port)
        and current.transport == "udp"
        and current.enabled is True
        and not current.backup
        and not current.proxy_configured
    ):
        return current

    parser = _FormFields(_SIP_ANCHOR)
    parser.feed(html)
    fields = parser.fields
    before = {name: value for name, value, _ in fields}
    backup_field = next(
        (name for name in ("SIP_BackupAddr_R", "SIP_RegAddr1_R") if name in before),
        None,
    )
    required = {
        "SIP_PhoneNum_R",
        "SIP_RegUser_R",
        "SIP_RegAddr_R",
        "SIP_RegPort_R",
        "SIP_RegPasswd_R",
        "SIP_Transport_RW",
        "SIP_PhoneLineEntry",
    }
    if (
        not backup_field
        or not required.issubset(before)
        or "SIP_EnableSipReg_RW" not in parser.checkboxes
    ):
        raise ValueError("Selected SIP form does not expose the required internal-line settings")
    if (
        before.get("SIP_ProxyUser_R")
        or before.get("SIP_ProxyAddr_R")
        or before.get("SIP_BackupProxyAddr_R")
    ):
        raise OccupiedSipAccountError("Line 2 has a separate proxy configuration requiring review")
    known_passwords = {"SIP_RegPasswd_R", "SIP_ProxyPasswd_R"}
    if any(typ == "password" and name not in known_passwords for name, _, typ in fields):
        raise ValueError("Selected SIP form contains an unsupported credential field")
    changes = {
        "SIP_PhoneNum_R": extension,
        "SIP_RegUser_R": extension,
        "SIP_RegAddr_R": server,
        "SIP_RegPort_R": str(port),
        "SIP_RegPasswd_R": password,
        "SIP_Transport_RW": "0",
        backup_field: "",
        "SIP_EnableSipReg_RW": "ON",
        "SIP_PhoneLineEntry": "2"
        if _LegacyLineSelect(html).value is not None
        else client._line_index(2),
    }
    if "SIP_ProxyPasswd_R" in before:
        changes["SIP_ProxyPasswd_R"] = ""
    if "SIP_EnableSipReg_RW" not in before:
        fields = [*fields, ("SIP_EnableSipReg_RW", "ON", "checkbox")]
    body = build_replay_body(fields, changes)
    result = client._post_sip_fields(
        body=body,
        changes=changes,
        before=before,
        password_fields=known_passwords,
        account=2,
    )
    if (
        (
            result.ext,
            result.phone_number,
            result.primary,
            result.primary_port,
            result.transport,
            result.enabled,
        )
        != (
            extension,
            extension,
            server,
            str(port),
            "udp",
            True,
        )
        or result.backup
        or result.proxy_configured
    ):
        raise RuntimeError("Line 2 readback does not match the requested internal account")
    if client.read_sip(account=1).to_dict() != carrier.to_dict():
        raise RuntimeError("Carrier line readback changed; review both accounts")
    verified_form = _FormFields(_SIP_ANCHOR)
    verified_form.feed(client._select_sip_account_page(2))
    verified_fields = {name: value for name, value, _ in verified_form.fields}
    for name in ("SIP_CodecSets_RW", "SIP_Dtmf_RW", "SIP_LineSigPort_RW", "SIP_ExpireTime_RW"):
        if name in before and verified_fields.get(name) != before[name]:
            raise RuntimeError("Unrelated line 2 settings changed; review the phone")
    return result


_GAIN_KEYS = {"DSP_HS_MIC_GAIN_RW", "DSP_HeadsetMicGain_RW"}
_JS_SELECTION = re.compile(
    r'getElementById\("([^"\n]+)"\)\.options\[parseInt\("(\d+)"\)-1\]\.selected\s*=\s*true'
)


class _AudioForm(HTMLParser):
    """Reconstruct browser-selected audio form fields, including firmware JS."""

    def __init__(self, html, *, model=None):
        super().__init__()
        self.form = None
        self.fields = None
        self.options = {}
        self.selected = {}
        self.select = None
        self.option = None
        self.unsupported = False
        self.model = model
        self.feed(html)
        if self.fields is None:
            raise ValueError("Headset microphone form is unavailable")
        for name, index in _JS_SELECTION.findall(html):
            if name in self.options and name in self.fields:
                options = self.options[name]
                if not 1 <= int(index) <= len(options):
                    raise ValueError("Invalid audio form selection")
                self.fields[name] = options[int(index) - 1][0]
                self.selected[name] = True

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.form = {}
        if self.form is None:
            return
        n = a.get("name")
        if tag == "input" and n:
            typ = (a.get("type") or "text").lower()
            if typ in {"button", "reset"} or (typ in {"checkbox", "radio"} and "checked" not in a):
                return
            if typ == "password":
                self.unsupported = True
            self.form[n] = a.get("value") or ""
        if tag == "select" and n:
            self.select = n
            self.options[n] = []
            self.form[n] = ""
        if tag == "option" and self.select:
            self.option = [a.get("value") or "", ""]
            self.options[self.select].append(self.option)
            if len(self.options[self.select]) == 1 or "selected" in a:
                self.form[self.select] = self.option[0]
            if "selected" in a:
                self.selected[self.select] = True

    def handle_data(self, data):
        if self.option is not None:
            self.option[1] += data

    def handle_endtag(self, tag):
        if tag == "option":
            self.option = None
        elif tag == "select":
            self.select = None
            self.option = None
        elif tag == "form" and self.form is not None:
            if _GAIN_KEYS.intersection(self.form):
                self.fields = self.form
            self.form = None

    @property
    def key(self):
        keys = _GAIN_KEYS.intersection(self.fields)
        if len(keys) != 1:
            raise ValueError("Ambiguous headset microphone form")
        return next(iter(keys))

    @property
    def gains(self):
        if self.model == "X3SG Lite" and self.key == "DSP_HeadsetMicGain_RW":
            # Field-verified X3SG Lite input is a numeric 1–9 gain index.
            return {(index - 5) * 3: str(index) for index in range(1, 10)}
        values = {}
        for value, label in self.options.get(self.key, []):
            match = re.fullmatch(r"\s*(-?\d+)\s*(?:dB)?\s*", label, re.I)
            if match:
                values[int(match[1])] = value
        return values

    @property
    def gain(self):
        if self.key in self.options and not self.selected.get(self.key):
            return None  # a browser default is not observed device state
        return next(
            (gain for gain, value in self.gains.items() if value == self.fields[self.key]), None
        )


def _audio_page(identity):
    return "/media.htm" if identity.model == "X3SG Lite" else "/audio.htm"


def read_headset_gain(client, *, expected_mac):
    identity = _require_identity(client, expected_mac)
    return _AudioForm(client._request(_audio_page(identity)), model=identity.model).gain


def repair_headset_gain(client, *, expected_mac, expected_gain, target_gain):
    """Apply a single observed headset gain change and verify other form values."""
    identity = _require_identity(client, expected_mac)
    page = _audio_page(identity)
    before = _AudioForm(client._request(page), model=identity.model)
    if before.gain == target_gain:
        return before.gain
    if before.gain is None or before.gain != expected_gain or target_gain not in before.gains:
        raise ValueError("Headset gain changed or target is unsupported")
    if (
        before.unsupported
        or before.fields.get("ReturnPage") != page
        or before.fields.get("DefaultSubmit") != "Apply"
    ):
        raise ValueError("Audio form does not support a verified Apply")
    sip_before = [client.read_sip(account=slot) for slot in (1, 2)]
    body = dict(before.fields)
    body[before.key] = before.gains[target_gain]
    # X3SG media page has JS-populated codec list widgets; the serialized codec
    # field remains authoritative, as in the observed browser submission.
    if page == "/media.htm":
        body.pop("disable_codec", None)
        body.pop("enable_codec", None)
    client._s.post(
        client._url(page), data=body, timeout=client._request_timeout()
    ).raise_for_status()
    after = _AudioForm(client._request(page), model=identity.model)
    changes = {
        name
        for name in set(before.fields) | set(after.fields)
        if before.fields.get(name) != after.fields.get(name)
    }
    if after.gain != target_gain or changes - {before.key}:
        raise RuntimeError("Headset gain or unrelated audio-form readback could not be verified")
    if [client.read_sip(account=slot) for slot in (1, 2)] != sip_before:
        raise RuntimeError("SIP account readback changed after headset repair")
    return after.gain
