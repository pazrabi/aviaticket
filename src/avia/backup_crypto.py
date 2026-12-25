"""Шифрование резервных копий открытым ключом (PyNaCl SealedBox).

Повторяет схему из roulette: сервер хранит только открытый ключ (`BACKUP_PUBLIC_KEY`),
приватный ключ лежит только у владельца на Маке. PyNaCl импортируется лениво:
без него бот работает, а зашифрованная отправка остаётся выключенной.
Формат файла: 8 байт метки MAGIC и далее шифртекст SealedBox.
"""
from __future__ import annotations

import base64
import binascii

MAGIC = b"AVBK1\x00\x00\x00"
KEY_BYTES = 32


def _parse_key(value: str | None, what: str) -> bytes:
    try:
        raw = base64.b64decode((value or "").strip(), validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ValueError(f"{what}: ожидается base64") from None
    if len(raw) != KEY_BYTES:
        raise ValueError(f"{what}: ожидается ровно {KEY_BYTES} байта")
    return raw


def parse_public_key(value: str | None) -> bytes:
    return _parse_key(value, "Открытый ключ")


def parse_private_key(value: str | None) -> bytes:
    return _parse_key(value, "Закрытый ключ")


def generate_keypair() -> tuple[str, str]:
    """Возвращает пару (public_key_b64, private_key_b64)."""
    from nacl.public import PrivateKey

    sk = PrivateKey.generate()
    return (
        base64.b64encode(bytes(sk.public_key)).decode("ascii"),
        base64.b64encode(bytes(sk)).decode("ascii"),
    )


def encrypt_bytes(data: bytes, public_key_b64: str) -> bytes:
    """MAGIC + шифртекст. Расшифровать может только владелец приватного ключа."""
    from nacl.public import PublicKey, SealedBox

    key = PublicKey(parse_public_key(public_key_b64))
    return MAGIC + SealedBox(key).encrypt(bytes(data))


def decrypt_bytes(data: bytes, private_key_b64: str) -> bytes:
    """Проверяет метку формата и расшифровывает данные."""
    from nacl.exceptions import CryptoError
    from nacl.public import PrivateKey, SealedBox

    if not data.startswith(MAGIC):
        raise ValueError("Неизвестный формат файла (нет метки AVBK1)")
    key = PrivateKey(parse_private_key(private_key_b64))
    try:
        return SealedBox(key).decrypt(bytes(data[len(MAGIC):]))
    except CryptoError:
        raise ValueError("Не удалось расшифровать: неверный ключ или файл повреждён") from None
