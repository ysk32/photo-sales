import base64
import hashlib

from allauth.mfa.adapter import DefaultMFAAdapter
from cryptography.fernet import Fernet
from django.conf import settings


class EncryptedMFAAdapter(DefaultMFAAdapter):
    """認証アプリと復旧コードの秘密の値を、DBの外の鍵で暗号化して保存する。"""

    @property
    def _fernet(self):
        key = hashlib.sha256(settings.MFA_ENCRYPTION_KEY.encode()).digest()
        return Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, text):
        return self._fernet.encrypt(text.encode()).decode()

    def decrypt(self, encrypted_text):
        return self._fernet.decrypt(encrypted_text.encode()).decode()
