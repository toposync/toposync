from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET

import pytest

from toposync_ext_cameras.onvif import client as onvif


@pytest.mark.parametrize(
    "body, expected",
    [
        ('<s:Code><s:Value>s:Sender</s:Value><s:Subcode>'
         '<s:Value>ter:InvalidArgVal</s:Value></s:Subcode></s:Code>'
         '<s:Reason><s:Text /></s:Reason>',
         'ONVIF SOAP fault (s:Sender / ter:InvalidArgVal)'),
        ('<s:Code><s:Value>s:Sender</s:Value></s:Code>'
         '<s:Reason><s:Text>  </s:Text></s:Reason>', 'ONVIF SOAP fault (s:Sender)'),
        ('<s:Code><s:Value>s:Sender</s:Value></s:Code>'
         '<s:Reason><s:Text>Invalid translation</s:Text></s:Reason>', 'Invalid translation'),
        ('<s:Code><s:Value>arbitrary device text</s:Value></s:Code>', 'ONVIF SOAP fault'),
        ('<s:Detail><s:Code><s:Value>ter:Unrelated</s:Value></s:Code></s:Detail>', 'ONVIF SOAP fault'),
        ('', 'ONVIF SOAP fault'),
    ],
)
def test_empty_soap_reason_preserves_only_fault_codes(body, expected):
    root = ET.fromstring(f'<s:Envelope xmlns:s="{onvif.SOAP12_NS}"><s:Body>'
                         f'<s:Fault>{body}</s:Fault></s:Body></s:Envelope>')
    assert onvif._soap_fault_text(root, soap_ns=onvif.SOAP12_NS) == expected


def test_soap_11_empty_reason_preserves_fault_code():
    root = ET.fromstring(f'<s:Envelope xmlns:s="{onvif.SOAP11_NS}"><s:Body><s:Fault>'
                         '<faultcode>s:Client</faultcode><faultstring />'
                         '</s:Fault></s:Body></s:Envelope>')
    assert onvif._soap_fault_text(root, soap_ns=onvif.SOAP11_NS) == 'ONVIF SOAP fault (s:Client)'


def test_fault_code_does_not_make_mutation_retryable(monkeypatch):
    from unittest.mock import AsyncMock

    error = onvif.OnvifError('ONVIF SOAP fault (s:Sender / ter:InvalidArgVal)')
    send = AsyncMock(side_effect=error)
    monkeypatch.setattr(onvif.OnvifClient, '_call', send)
    monkeypatch.setattr(onvif.OnvifClient, '_resolve_ptz_transport',
                        AsyncMock(return_value=('1.2', onvif.SOAP12_NS, 'digest')))
    client = onvif.OnvifClient(xaddr='http://camera.test/onvif')
    with pytest.raises(onvif.OnvifAmbiguousMutationError, match='InvalidArgVal') as failure:
        asyncio.run(client.relative_move('http://camera.test/ptz', profile_token='main',
                                        pan=0, tilt=.004, zoom=0))
    assert failure.value.__cause__ is error
    assert send.await_count == 1
