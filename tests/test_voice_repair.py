from unittest.mock import Mock

import pytest

from pyfanvil import DeviceInfo, FanvilWebConfig, OccupiedSipAccountError, SipAccount
from pyfanvil.voice_repair import _AudioForm
from pyfanvil.webconfig import ENCODE_PREFIX

MAC = "0C:38:3E:2C:A3:76"
SERVER = "10.253.250.11"


def form(extension="106", backup="sbc.example", enabled=True):
    return f'''<form><select name="SIP_PhoneLineEntry"><option value="1">1</option>
    <option value="2" selected>2</option></select></form>
    <form><input name="SIP_PhoneLineEntry" type="hidden" value="">
    <input name="SIP_PhoneNum_R" value="{extension}">
    <input name="SIP_RegUser_R" value="{extension}">
    <input name="SIP_RegAddr_R" value="{SERVER}"><input name="SIP_RegPort_R" value="5062">
    <input name="SIP_RegAddr1_R" value="{backup}"><input name="SIP_RegPort1_R" value="5060">
    <input name="SIP_RegPasswd_R" type="password" value="masked">
    <input name="SIP_ProxyPasswd_R" type="password" value="">
    <select name="SIP_Transport_RW"><option value="0" selected>UDP</option></select>
    <input name="SIP_EnableSipReg_RW" type="checkbox" value="ON" {"checked" if enabled else ""}>
    <input name="SIP_ExpireTime_RW" value="30"><input name="SIP_CodecSets_RW" value="G711U">
    <input name="DefaultSubmit" type="submit" value="Apply"></form>'''


def client():
    c = FanvilWebConfig("phone.example", "user", "password")
    c.identify = Mock(return_value=DeviceInfo(MAC.lower(), "X3S/X3SP"))
    c.read_sip = Mock(
        return_value=SipAccount(
            "T21_106", "carrier.example", "5060", None, None, False, phone_number="T21_106"
        )
    )
    c._select_sip_account_page = Mock(side_effect=[form(), form(backup="")])
    c._post_sip_fields = Mock(
        return_value=SipAccount(
            "106",
            SERVER,
            "5062",
            "",
            "5060",
            False,
            phone_number="106",
            transport="udp",
            enabled=True,
        )
    )
    return c


def repair(c):
    return c.repair_internal_line(
        expected_mac=MAC, extension="106", server=SERVER, port=5062, password="current-sip-secret"
    )


def test_vpn_repair_replays_verified_line_with_actual_secret_and_preserves_carrier():
    c = client()
    result = repair(c)
    assert not result.backup
    data = dict(c._post_sip_fields.call_args.kwargs["body"])
    assert data["SIP_PhoneLineEntry"] == "2"
    assert data["SIP_RegAddr1_R"] == ""
    assert data["SIP_RegPasswd_R"].startswith(ENCODE_PREFIX)
    assert "masked" not in str(data)
    assert data["SIP_EnableSipReg_RW"] == "ON"
    assert data["SIP_ExpireTime_RW"] == "30"
    assert data["SIP_CodecSets_RW"] == "G711U"
    assert c.read_sip.call_count == 2
    assert all(call.kwargs == {"account": 1} for call in c.read_sip.call_args_list)


def test_vpn_repair_noop_when_aligned():
    c = client()
    c._select_sip_account_page = Mock(return_value=form(backup=""))
    assert not repair(c).backup
    c._post_sip_fields.assert_not_called()


def test_vpn_repair_refuses_wrong_identity_or_occupied_line():
    c = client()
    c._select_sip_account_page = Mock(return_value=form(extension="999"))
    with pytest.raises(OccupiedSipAccountError):
        repair(c)
    c._post_sip_fields.assert_not_called()
    c.identify.return_value = DeviceInfo("0c:38:3e:00:00:00", "X3S/X3SP")
    with pytest.raises(ValueError, match="identity"):
        repair(c)


def test_audio_form_does_not_treat_default_option_as_observed_gain():
    html = (
        '<form><select name="DSP_HS_MIC_GAIN_RW"><option value="3">-6</option>'
        '<option value="5">0</option></select></form>'
    )
    assert _AudioForm(html).gain is None
    assert (
        _AudioForm(
            html + '<script>getElementById("DSP_HS_MIC_GAIN_RW").options['
            'parseInt("2")-1].selected = true</script>'
        ).gain
        == 0
    )


def test_audio_gain_numeric_x3sg_input():
    form = _AudioForm(
        '<form><input name="DSP_HeadsetMicGain_RW" value="3"></form>', model="X3SG Lite"
    )
    assert form.gain == -6
    assert form.gains[0] == "5"


def test_headset_repair_replays_form_and_checks_both_lines():
    c = client()
    c.identify.return_value = DeviceInfo(MAC.lower(), "X3SG Lite")

    def audio(index):
        return (
            f'<form><input name="DSP_HeadsetMicGain_RW" value="{index}">'
            '<input name="ReturnPage" value="/media.htm">'
            '<input name="DefaultSubmit" value="Apply">'
            '<input name="DSP_OtherGain_RW" value="5"></form>'
        )

    c._request = Mock(side_effect=[audio(3), audio(5)])
    c._s = Mock()
    assert c.repair_headset_gain(expected_mac=MAC, expected_gain=-6, target_gain=0) == 0
    assert c._s.post.call_args.kwargs["data"]["DSP_HeadsetMicGain_RW"] == "5"
    assert c._s.post.call_args.kwargs["data"]["DSP_OtherGain_RW"] == "5"
    assert [call.kwargs["account"] for call in c.read_sip.call_args_list] == [1, 2, 1, 2]
