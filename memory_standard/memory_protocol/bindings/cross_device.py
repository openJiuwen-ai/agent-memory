from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..reference.host import InvalidSessionError, ReferenceHost


class CrossDeviceBindingError(Exception):
    def __init__(self, status: str, message: str = "") -> None:
        super().__init__(message or status)
        self.status = status


def _hmac(key: bytes, value: bytes) -> bytes:
    return hmac.new(key, value, hashlib.sha256).digest()


@dataclass
class DeviceMember:
    account_id: str
    device_id: str
    channel_key: bytes


class SecureDeviceChannel:
    """Authenticated encrypted same-account channel for the local simulator.

    Real platforms must replace this class with their device-to-device channel;
    the adapter boundary keeps platform-native transport outside the protocol.
    """

    def __init__(
        self,
        *,
        sender: DeviceMember,
        receiver: DeviceMember,
        key: bytes,
    ) -> None:
        if sender.account_id != receiver.account_id:
            raise CrossDeviceBindingError(
                "unauthenticated", "devices belong to different accounts"
            )
        if not key:
            raise CrossDeviceBindingError("unauthenticated", "empty channel key")
        self.sender = sender
        self.receiver = receiver
        self._aead = AESGCM(key)
        self._nonces: set[bytes] = set()
        self._used_bidirectional = True

    def seal(self, plaintext: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        ciphertext = self._aead.encrypt(nonce, plaintext, self.sender.device_id.encode())
        return nonce + ciphertext

    def open(self, sealed: bytes) -> bytes:
        if len(sealed) < 29:
            raise CrossDeviceBindingError("unauthenticated", "truncated channel message")
        nonce, ciphertext = sealed[:12], sealed[12:]
        if nonce in self._nonces:
            raise CrossDeviceBindingError("unauthenticated", "replayed channel nonce")
        self._nonces.add(nonce)
        try:
            return self._aead.decrypt(
                nonce, ciphertext, self.sender.device_id.encode()
            )
        except Exception as error:
            raise CrossDeviceBindingError(
                "unauthenticated", "channel authentication failed"
            ) from error


class TrustedAppRegistry:
    """Simulated OS app-signature provider; no request field is trusted."""

    def __init__(self) -> None:
        self.app_keys: dict[tuple[str, str], tuple[str, bytes]] = {}

    def register_app(
        self, device_id: str, app_handle: str, *, client_id: str, key: bytes
    ) -> None:
        self.app_keys[(device_id, app_handle)] = (client_id, key)

    def sign(
        self, device_id: str, app_handle: str, request: bytes, nonce: str
    ) -> str:
        _client, key = self.app_keys[(device_id, app_handle)]
        body = nonce.encode() + device_id.encode() + request
        return _hmac(key, body).hex()

    def verify(
        self,
        device_id: str,
        app_handle: str,
        request: bytes,
        nonce: str,
        proof: str,
    ) -> str | None:
        entry = self.app_keys.get((device_id, app_handle))
        if entry is None:
            return None
        client_id, key = entry
        body = nonce.encode() + device_id.encode() + request
        expected = _hmac(key, body).hex()
        if not hmac.compare_digest(expected, proof):
            return None
        return client_id


class CrossDeviceBinding:
    """Simulated BD-06..BD-09 adapter, with proof checked out-of-band."""

    def __init__(
        self,
        host: ReferenceHost,
        *,
        local_device_id: str,
        account_id: str,
        apps: TrustedAppRegistry,
    ) -> None:
        self.host = host
        self.local_device_id = local_device_id
        self.account_id = account_id
        self.apps = apps
        self.confirmation_surface: str | None = None
        self.trusted_devices: set[str] = set()

    def route_confirmation(self, sender_device: str, trusted: bool) -> str:
        self.confirmation_surface = (
            sender_device if trusted else self.local_device_id
        )
        return self.confirmation_surface

    def invoke(
        self,
        request: bytes,
        session: str | None,
        *,
        sender_device: str,
        app_handle: str,
        nonce: str,
        app_proof: str,
    ) -> tuple[bytes, str | None]:
        client_id = self.apps.verify(
            sender_device, app_handle, request, nonce, app_proof
        )
        if client_id is None or client_id not in self.host.clients:
            raise CrossDeviceBindingError(
                "unauthenticated", "Client app signature proof failed"
            )
        try:
            reply = self.host.receive_json(
                request, client_id=client_id, session_id=session
            )
        except InvalidSessionError as error:
            raise CrossDeviceBindingError("invalid_session", str(error)) from error
        except (ConnectionError, TimeoutError) as error:
            raise CrossDeviceBindingError("unavailable", str(error)) from error
        payload = json.dumps(
            reply.envelope, ensure_ascii=False, separators=(",", ":")
        ).encode()
        return payload, reply.session_id or session

    def invoke_with_channel(
        self,
        sealed_request: bytes,
        session: str | None,
        *,
        channel: SecureDeviceChannel,
        app_handle: str,
        nonce: str,
        app_proof: str,
        reply_channel: SecureDeviceChannel | None = None,
    ) -> tuple[bytes, str | None]:
        if channel.receiver.device_id != self.local_device_id:
            raise CrossDeviceBindingError("unauthenticated", "wrong receiving device")
        if channel.receiver.account_id != self.account_id:
            raise CrossDeviceBindingError("unauthenticated", "wrong account")
        opened = channel.open(sealed_request)
        response, new_session = self.invoke(
            opened,
            session,
            sender_device=channel.sender.device_id,
            app_handle=app_handle,
            nonce=nonce,
            app_proof=app_proof,
        )
        if reply_channel is not None:
            if reply_channel.sender.device_id != self.local_device_id:
                raise CrossDeviceBindingError("unauthenticated", "wrong reply sender")
            response = reply_channel.seal(response)
        return response, new_session
