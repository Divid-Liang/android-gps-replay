"""Read package metadata from Android's binary XML, without executing an APK."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import zipfile


def manifest_info(data):
    strings = []
    result = {}
    offset = struct.unpack_from('<H', data, 2)[0]

    def text(index):
        return strings[index] if index != 0xffffffff else None

    while offset + 8 <= len(data):
        kind, header, size = struct.unpack_from('<HHI', data, offset)
        if size < header or offset + size > len(data):
            raise ValueError('Invalid binary XML chunk')
        if kind == 1:
            count, styles, flags, start, style_start = struct.unpack_from('<5I', data, offset + 8)
            offsets = struct.unpack_from('<' + 'I' * count, data, offset + header)
            utf8 = bool(flags & 0x100)
            for relative in offsets:
                cursor = offset + start + relative
                if utf8:
                    char_count = data[cursor]
                    cursor += 2 if char_count & 0x80 else 1
                    length = data[cursor]
                    cursor += 1
                    if length & 0x80:
                        length = ((length & 0x7f) << 8) | data[cursor]
                        cursor += 1
                    strings.append(data[cursor:cursor + length].decode('utf-8'))
                else:
                    length = struct.unpack_from('<H', data, cursor)[0]
                    cursor += 2
                    if length & 0x8000:
                        length = ((length & 0x7fff) << 16) | struct.unpack_from('<H', data, cursor)[0]
                        cursor += 2
                    strings.append(data[cursor:cursor + length * 2].decode('utf-16le'))
        elif kind == 0x102:
            ext = offset + header
            namespace, name = struct.unpack_from('<II', data, ext)
            attr_start, attr_size, count = struct.unpack_from('<HHH', data, ext + 8)
            tag = text(name)
            if tag in ('manifest', 'uses-sdk', 'application'):
                attrs = {}
                for index in range(count):
                    item = ext + attr_start + index * attr_size
                    ns, key, raw = struct.unpack_from('<III', data, item)
                    typed_size, res0, value_type, value = struct.unpack_from('<HBBI', data, item + 12)
                    if raw != 0xffffffff:
                        decoded = text(raw)
                    elif value_type == 3:
                        decoded = text(value)
                    elif value_type == 0x12:
                        decoded = bool(value)
                    else:
                        decoded = value
                    attrs[text(key)] = decoded
                result[tag] = attrs
        offset += size
    return result


def main(path):
    package = Path(path)
    digest = hashlib.sha256()
    md5 = hashlib.md5()
    with package.open('rb') as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b''):
            digest.update(chunk)
            md5.update(chunk)
    with zipfile.ZipFile(package) as apk:
        if apk.testzip() is not None:
            raise ValueError('APK ZIP CRC verification failed')
        result = manifest_info(apk.read('AndroidManifest.xml'))
        result.update({'bytes': package.stat().st_size, 'sha256': digest.hexdigest(),
                       'md5': md5.hexdigest(), 'zip_crc_verified': True,
                       'native_abis': sorted({p.split('/')[1] for p in apk.namelist() if p.startswith('lib/') and p.count('/') >= 2})})
        try:
            from cryptography.hazmat.primitives.serialization.pkcs7 import load_der_pkcs7_certificates
            from cryptography.hazmat.primitives import hashes
            certificates = []
            for name in apk.namelist():
                if name.upper().startswith('META-INF/') and name.upper().endswith(('.RSA', '.DSA', '.EC')):
                    for cert in load_der_pkcs7_certificates(apk.read(name)):
                        certificates.append({'subject': cert.subject.rfc4514_string(), 'sha256': cert.fingerprint(hashes.SHA256()).hex()})
            result['signer_certificates'] = certificates
        except ImportError:
            result['signer_certificates'] = 'Certificate reader unavailable; Android must verify the APK at installation.'
    output = package.with_suffix('.inspection.json')
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key != 'application'}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main(sys.argv[1])
