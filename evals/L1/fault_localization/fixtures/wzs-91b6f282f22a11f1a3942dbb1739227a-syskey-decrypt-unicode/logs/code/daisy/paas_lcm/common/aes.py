# Licensed under the Apache License, Version 2.0 (the "License"); you may not
# use this file except in compliance with the License. You may obtain a copy of
# the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations under
# the License.

import base64
import hashlib
import os
import six

from Crypto.Cipher import AES
from Crypto import Random
from Crypto.Random import random
# NOTE(jokke): simplified transition to py3, behaves like py2 xrange
import socket
from sys import argv
from Crypto.Util.Padding import pad, unpad
if os.path.exists('/var/run/user_data_server.socket'):
    ROOTKEYSERVER = '/var/run/user_data_server.socket'
else:
    ROOTKEYSERVER = "/var/run/root_key_server.socket"
MAXLINE = 1024
keydata = ''

_SYSKEY_FILE = '/etc/.syskey'
_DEFAULT_KEY_FILE = '/etc/.default_value'


class AESEncryptor:
    @staticmethod
    def encrypt(plaintext, key, blocksize):
        init_vector = Random.get_random_bytes(16)
        cypher = AES.new(key.encode(), AES.MODE_CBC, init_vector)
        plaintext_bytes = plaintext.encode('utf-8') + b'\x00'
        padded_data = pad(plaintext_bytes, blocksize, style='pkcs7')
        encrypted = cypher.encrypt(padded_data)
        return AESEncryptor._build_basic_part(init_vector, encrypted)

    @staticmethod
    def decrypt(basic_part, key):
        iv = basic_part[1:17]
        encrypted_data = basic_part[17:]
        cypher = AES.new(key.encode(), AES.MODE_CBC, iv)
        decrypted = cypher.decrypt(encrypted_data)
        unpadded = unpad(decrypted, cypher.block_size, style='pkcs7')
        if unpadded[-1] != 0x00:
            raise ValueError('invalid last byte')

        return unpadded[:-1].decode('utf-8', errors='strict')

    @staticmethod
    def _build_basic_part(iv, encrypted):
        basic_part = base64.urlsafe_b64encode(
            b'\x80' + iv + encrypted)
        signature = hashlib.md5(basic_part).hexdigest()
        return basic_part.decode('UTF-8') + signature


class LegacyAESEncryptor:
    @staticmethod
    def _pad_legacy(text, blocksize):
        pad_length = (blocksize - len(text) % blocksize)
        sr = random.StrongRandom()
        padding = ''.join(chr(sr.randint(1, 0xFF))
                          for _ in range(pad_length - 1))
        return (text + chr(0) + padding).encode('ascii', errors='replace')

    @classmethod
    def encrypt(cls, plaintext, key, blocksize):
        init_vector = Random.get_random_bytes(16)
        cypher = AES.new(key.encode(), AES.MODE_CBC, init_vector)
        padded = cypher.encrypt(cls._pad_legacy(str(plaintext), blocksize))
        return cls._build_basic_part(init_vector, padded)

    @staticmethod
    def decrypt(basic_part, key):
        cypher = AES.new(key.encode(), AES.MODE_CBC, basic_part[1:17])
        padded = cypher.decrypt(basic_part[17:])
        rfind_pos = padded.decode('utf-8', errors='replace').rfind(chr(0))
        if rfind_pos == -1:
            raise ValueError('Legacy decryption failed')
        return padded[:rfind_pos].decode('utf-8')

    @staticmethod
    def _build_basic_part(iv, encrypted):
        basic_part = base64.urlsafe_b64encode(
            b'\x80' + iv + encrypted)
        signature = hashlib.md5(basic_part).hexdigest()
        return basic_part.decode('UTF-8') + signature


def aes_encrypt(plaintext, key='', blocksize=16):
    default_key = _read_key_from_file(_DEFAULT_KEY_FILE)
    if not key:
        key = get_secure_key() or default_key
    if not key:
        return plaintext

    encryptor = AESEncryptor if key != default_key or not default_key \
        else LegacyAESEncryptor
    return encryptor.encrypt(plaintext, key, blocksize)


def aes_default_encrypt(plaintext, blocksize=16):
    key = _read_key_from_file(_DEFAULT_KEY_FILE)
    return LegacyAESEncryptor.encrypt(plaintext, key, blocksize)


def aes_decrypt(ciphertext, key=''):
    """Decrypts ciphertext.

    :param key: AES secret key
    :param ciphertext: The encrypted text to decrypt

    :returns : Resulting plaintext
    """
    current_key = _read_key_from_file(_SYSKEY_FILE)
    default_key = _read_key_from_file(_DEFAULT_KEY_FILE)
    if not (key or current_key or default_key):
        return ciphertext
    try:
        if not test(ciphertext):
            return ciphertext
    except Exception:
        return ciphertext

    try:
        basic_part = base64.urlsafe_b64decode(str(ciphertext[:-32]))
    except Exception:
        return ciphertext
    return _decrypt(basic_part, key, current_key, default_key)


def _decrypt(basic_part, user_key, current_key, default_key):
    encryptors = [AESEncryptor, LegacyAESEncryptor]

    for encryptor_cls in encryptors:
        keys = []
        if user_key:
            keys.append(user_key)
        if encryptor_cls == AESEncryptor and current_key not in keys:
            keys.append(current_key)
        if encryptor_cls == LegacyAESEncryptor:
            legacy_key = default_key or current_key
            if legacy_key not in keys:
                keys.append(legacy_key)

        for key in keys:
            try:
                return encryptor_cls.decrypt(basic_part, key)
            except Exception:
                continue

    raise ValueError('Failed to decrypt: invalid credentials')


def _read_key_from_file(file_path):

    if os.path.exists(file_path) and os.access(file_path, os.R_OK):
        with open(file_path) as f:
            return f.read().strip()
    return ''


def get_secure_key():
    key = ''
    root_key = get_key()
    if root_key:
        return root_key.strip()
    if os.path.exists('/etc/.syskey'):
        with open('/etc/.syskey') as f:
            key = f.read()
    return key.strip()


def test(text):
    basic_part = text[:-32]
    signature = text[-32:]

    encode_basic_part = basic_part.encode('utf-8')
    if hashlib.md5(encode_basic_part).hexdigest() != signature:  # nosec
        return False

    try:
        basic_part = base64.urlsafe_b64decode(str(basic_part))
    except Exception:
        return False

    if not basic_part or six.indexbytes(basic_part, 0) != 0x80:
        return False
    return True


def get_key(KEYNAME='syskey'):
    global keydata
    if keydata:
        return keydata
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(ROOTKEYSERVER)
        sock.sendall(("get_key %s " % KEYNAME).encode('utf-8'))
        data = sock.recv(MAXLINE).decode("utf-8", "ignore")
        keydata = data.split(" ")[2]
        return keydata
    except Exception:
        return ""
    finally:
        sock.close()


def save_key(value, KEYNAME='syskey'):
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(ROOTKEYSERVER)
        sock.sendall(("save_key %s %s" % (KEYNAME, value)).encode('utf-8'))
        global keydata
        keydata = value
        return 'save key sucess'
    except Exception:
        return 'save key sucess'
    finally:
        sock.close()


def usage():
    print("Usage: python aes.py <CMD> <TEXT>;\n"
          "  <CMD>:\n"
          "    encrypt: encrypt the <TEXT> your input;\n"
          "    decrypt: decrypt the <TEXT> your input;\n"
          "    test:    test the <TEXT> is encrypted;\n"
          "    get_key:    get the value of syskey;\n"
          "    save_key:   save the value of syskey\n"
          "  <TEXT>: some chars.")


def main():
    key_map = {
        "encrypt": {'func': aes_encrypt},
        "decrypt": {'func': aes_decrypt},
        "test": {'func': test},
        "get_key": {'func': get_key},
        "save_key": {'func': save_key},
    }
    if len(argv) != 3:
        usage()
        return 1

    script, cmd, text = argv
    if cmd not in list(key_map.keys()):
        usage()
        return 1

    if cmd in ["encrypt"]:
        print("secret do not leak to console.")
        return
    else:
        print(key_map[cmd]['func'](text))
        return


if __name__ == '__main__':
    main()
