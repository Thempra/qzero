#!/usr/bin/env python3
"""Informe CBOM + postura post-cuántica y subida a DefectDojo.

Lo invoca el workflow de seguridad justo después del paso de SonarQube.

Tres fuentes de inventario, combinadas y deduplicadas:

  1. `cbom.json` del plugin `sonar-cryptography` (plugin key `crypto` de
     SonarQube). Cubre usos de la librería `cryptography` (Python),
     `javax.crypto` (Java) y `System.Security.Cryptography` (.NET).
     Se genera si el quality profile del lenguaje tiene activa la regla
     "Cryptographic Inventory (CBOM)" y el repo declara
     `sonar.cryptoScanner.cbom=cbom`.

  2. **CBOMkit-theia** (IBM Research) sobre el árbol de trabajo: detecta
     certificados X.509, claves y material criptográfico real en ficheros
     (`*.pem`, `*.crt`, `*.key`, `*.p12`, keystores...), que es justo lo que
     el plugin de Sonar *no* ve porque no analiza ficheros de material.
     El binario se descarga del paquete genérico de Forgejo
     (`CBOMKIT_THEIA_URL`) y se cachea en `/tmp`. Si no se puede descargar,
     se degrada a warning y se continúa.

  3. Inventario de respaldo por análisis estático del código fuente: busca
     uso de criptografía en bibliotecas estándar y APIs nativas
     (hashlib, hmac, ssl, pbkdf2_hmac, node:crypto, Go crypto/*, JCA,
     System.Security, Dart crypto). Necesario porque el plugin de Sonar no
     detecta stdlib y la mayoría de repos quedaría con CBOM vacío.

Qué hace:
  1. Reúne los activos de las tres fuentes sin duplicar.
  2. Clasifica cada uno por riesgo cuántico (NIST IR 8547 / CNSA 2.0):
     ROTO (MD5/SHA-1/DES/RC4...), SHOR (RSA/ECC/DH/DSA/EdDSA...),
     GROVER (simétricos <=128 bits / PRNG no criptográfica), OK.
  3. Emite ::warning por hallazgo grave y una tabla de resumen en el run.
  4. Escribe el CBOM agregado (CycloneDX 1.6) y lo sube a DefectDojo como
     "CycloneDX Scan" con `test_title=CBOM`.
  5. Corta el job sólo si CBOM_ENFORCE=true y hay activos ROTO o SHOR.

Variables: DOJO_URL, DOJO_API_TOKEN, PROJECT_KEY, COMMIT_SHA (opt),
BRANCH/REF_NAME (opt), CBOM_ENFORCE ('true' para cortar), CBOM_SCAN=off
para omitir, CBOM_THEIA=off para no usar CBOMkit-theia, CBOM_ROOT (raíz),
CBOMKIT_THEIA_URL (origen del binario).

Salida: exit 0 salvo CBOM_ENFORCE=true con hallazgos graves. Nunca rompe el
job por un fallo de red al descargar theia o al subir a DefectDojo.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PRODUCT = (
    os.environ.get("PROJECT_KEY")
    or os.environ.get("FORGEJO_REPOSITORY")
    or "unknown"
).split("/")[-1]
COMMIT = os.environ.get("COMMIT_SHA", "")
BRANCH = os.environ.get("REF_NAME") or os.environ.get("BRANCH") or ""
DOJO = os.environ.get("DOJO_URL", "").rstrip("/")
TOKEN = os.environ.get("DOJO_API_TOKEN", "")
ENFORCE = os.environ.get("CBOM_ENFORCE", "false").lower() in ("1", "true", "yes")
USE_THEIA = os.environ.get("CBOM_THEIA", "on").lower() not in ("off", "0", "false")
SCAN_TYPE = "CycloneDX Scan"
TEST_TITLE = "CBOM"
ROOT = Path(os.environ.get("CBOM_ROOT", ".")).resolve()
THEIA_URL = os.environ.get(
    "CBOMKIT_THEIA_URL",
    "https://code.thempra.net/api/packages/Thempra/generic/cbomkit-theia/"
    "1.1.0/cbomkit-theia-linux-amd64",
)
THEIA_LOCAL = Path(os.environ.get("CBOMKIT_THEIA_BIN", "/tmp/cbomkit-theia"))

# --- Clasificación por riesgo cuántico -------------------------------------
# Shor rompe la clave pública (RSA/ECC/DH/DSA/EdDSA): migrar a PQC (ML-KEM,
# ML-DSA, SLH-DSA). Grover reduce a la mitad los bits efectivos de simétricos:
# AES-128 -> 64 bits efectivos; el objetivo es AES-256 / SHA-384+.
BROKEN = {
    "md2", "md4", "md5", "sha-1", "sha1", "des", "3des", "tripledes", "rc2",
    "rc4", "arc4", "blowfish", "cast5",
}
SHOR = (
    "rsa", "ec-", "ecdsa", "ecdh", "ecies", "ed25519", "ed448", "x25519",
    "x448", "diffie-hellman", "dh-", "-dh", "dsa", "elgamal", "secp",
    "prime256", "p-256", "p-384", "p-521",
)
GROVER_WEAK = {"aes-128", "aes128", "aes_128", "chacha20", "sha-224", "sha224", "hmac-sha1"}

# Señales de criptografía por lenguaje -> (regex, lang, name, kind, quantum_hint)
SIGNATURES = [
    # Python stdlib
    (r"\bhashlib\.md5\b", "py", "MD5", "hash", "broken"),
    (r"\bhashlib\.sha1\b", "py", "SHA-1", "hash", "broken"),
    (r"\bhashlib\.sha224\b", "py", "SHA-224", "hash", "grover"),
    (r"\bhashlib\.sha256\b", "py", "SHA-256", "hash", "ok"),
    (r"\bhashlib\.sha384\b|\bhashlib\.sha3_384\b", "py", "SHA-384", "hash", "ok"),
    (r"\bhashlib\.sha512\b|\bhashlib\.sha3_512\b", "py", "SHA-512", "hash", "ok"),
    (r"\bhashlib\.blake2[bs]\b", "py", "BLAKE2", "hash", "ok"),
    (r"\bpbkdf2_hmac\b", "py", "PBKDF2", "kdf", "ok"),
    (r"\bscrypt\b", "py", "scrypt", "kdf", "ok"),
    (r"\bhmac\.new\b", "py", "HMAC", "mac", "ok"),
    (r"\bsecrets\.token_\w+", "py", "CSPRNG (secrets)", "rng", "ok"),
    (r"\brandom\.(random|randint|choice|randrange)\b", "py", "PRNG no criptográfica (random)", "rng", "weak"),
    (r"\bssl\.SSLContext\b", "py", "TLS (ssl.SSLContext)", "protocol", "ok"),
    (r"PROTOCOL_TLSv1\b(?!_1)|PROTOCOL_SSLv", "py", "TLS 1.0/1.1/SSLv3", "protocol", "broken"),
    (r"\bfrom cryptography\b|\bimport cryptography\b", "py", "librería cryptography", "library", "ok"),
    (r"\bCipher\(algorithms\.AES\b", "py", "AES", "block-cipher", "ok"),
    (r"\brsa\.generate_private_key\b", "py", "RSA", "pke", "shor"),
    (r"\bec\.generate_private_key\b|\bSECP256R1\b", "py", "ECDSA/ECDH", "signature", "shor"),
    # Node / JS / TS
    (r"createHash\(['\"](md5|sha1)['\"]", "js", "MD5/SHA-1 (node)", "hash", "broken"),
    (r"createHash\(['\"](sha256|sha384|sha512)['\"]", "js", "SHA-2 (node)", "hash", "ok"),
    (r"createHmac\(", "js", "HMAC (node)", "mac", "ok"),
    (r"generateKeyPair\(['\"]rsa", "js", "RSA (node)", "pke", "shor"),
    (r"generateKeyPair\(['\"]ec", "js", "ECDSA/ECDH (node)", "signature", "shor"),
    (r"subtle\.(encrypt|decrypt|sign|verify|deriveKey|digest)", "js", "WebCrypto", "library", "ok"),
    (r"tls\.createServer|https\.createServer", "js", "TLS (node)", "protocol", "ok"),
    # Java / Kotlin
    (r"\bjavax\.crypto\b|\bjava\.security\b", "java", "JCA (javax.crypto)", "library", "ok"),
    (r"KeyPairGenerator\.getInstance\(\s*\"RSA", "java", "RSA (JCA)", "pke", "shor"),
    (r"KeyPairGenerator\.getInstance\(\s*\"(EC|ECDSA)", "java", "ECDSA (JCA)", "signature", "shor"),
    (r"MessageDigest\.getInstance\(\s*\"(MD5|SHA-?1)", "java", "MD5/SHA-1 (JCA)", "hash", "broken"),
    (r"MessageDigest\.getInstance\(\s*\"SHA-?(256|384|512)", "java", "SHA-2 (JCA)", "hash", "ok"),
    # C# / .NET
    (r"System\.Security\.Cryptography", "cs", ".NET Cryptography", "library", "ok"),
    (r"\bMD5\.Create|\bSHA1\.Create", "cs", "MD5/SHA-1 (.NET)", "hash", "broken"),
    (r"\bRSA\.Create", "cs", "RSA (.NET)", "pke", "shor"),
    (r"\bECDsa\.Create", "cs", "ECDSA (.NET)", "signature", "shor"),
    # Go
    (r"\"crypto/(rsa|ecdsa|ecdh|elliptic)\"", "go", "RSA/ECC (Go)", "pke", "shor"),
    (r"\"crypto/(md5|sha1)\"", "go", "MD5/SHA-1 (Go)", "hash", "broken"),
    (r"\"crypto/(sha256|sha512)\"", "go", "SHA-2 (Go)", "hash", "ok"),
    (r"\"crypto/tls\"", "go", "TLS (Go)", "protocol", "ok"),
]

SKIP_DIRS = {
    ".git", ".venv", "venv", "env", "node_modules", "__pycache__", "site-packages",
    "dist", "build", ".scannerwork", "coverage", ".mypy_cache", ".pytest_cache",
    "vendor", ".next", "out", "target", "bin", "obj",
}
TEXT_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".cs", ".go", ".php", ".rb"}


def warn(msg):
    print(f"::warning title=CBOM::{msg}")


def norm(name):
    return (name or "").lower().replace(" ", "").replace("_", "-")


def classify(name, hint=None):
    """Devuelve (nivel, motivo). Nivel: broken|shor|grover|ok."""
    low = norm(name)
    if hint in ("broken", "shor", "grover", "weak"):
        return ("grover" if hint == "weak" else hint), {
            "broken": "roto incluso en clásico",
            "shor": "roto por Shor (clave pública)",
            "grover": "debilitado por Grover (margen justo)",
            "weak": "generador no criptográfico: predecible",
        }[hint]
    if any(b in low for b in BROKEN):
        return "broken", "roto incluso en clásico"
    if any(s in low for s in SHOR):
        return "shor", "roto por Shor (clave pública)"
    if low in GROVER_WEAK:
        return "grover", "debilitado por Grover (margen justo)"
    return "ok", "sin riesgo cuántico conocido"


# --- Fuente 1: cbom.json del plugin ---------------------------------------
def find_plugin_cbom():
    cands = [ROOT / "cbom.json"]
    cands += sorted(p for p in ROOT.glob("**/cbom.json")
                    if not any(part in SKIP_DIRS for part in p.parts))
    for c in cands:
        try:
            data = json.loads(c.read_text())
        except Exception:
            continue
        if not data.get("components"):
            continue
        # Ignorar el CBOM que generó este mismo script en una ejecución previa:
        # si no, el inventario estático se lee como si viniera del plugin.
        tools = [t.get("name", "") for t in (data.get("metadata") or {}).get("tools", [])]
        if "cbom_report.py" in tools:
            continue
        return c, data
    return None, None


def assets_from_plugin(bom):
    out = []
    for comp in bom.get("components", []) or []:
        cp = comp.get("cryptoProperties") or {}
        ap = cp.get("algorithmProperties") or {}
        name = comp.get("name") or ap.get("algorithmSuite") or "desconocido"
        level, why = classify(name, ap.get("primitive"))
        out.append({
            "name": name,
            "kind": cp.get("assetType", "algorithm"),
            "level": level,
            "why": why,
            "source": "sonar-cryptography",
            "primitive": ap.get("primitive", ""),
            "bits": ap.get("parameterSetIdentifier", ""),
            "ocurrences": 1,
        })
    return out


# --- Fuente 2: CBOMkit-theia (material criptográfico en ficheros) ----------
def theia_binary():
    """Devuelve la ruta a un cbomkit-theia ejecutable, o None."""
    if not USE_THEIA:
        return None
    if THEIA_LOCAL.is_file() and os.access(THEIA_LOCAL, os.X_OK):
        return THEIA_LOCAL
    onpath = shutil.which("cbomkit-theia")
    if onpath:
        return Path(onpath)
    try:
        tmp = Path(tempfile.mkdtemp(prefix="theia-")) / "cbomkit-theia"
        req = Request(THEIA_URL, headers={"User-Agent": "cbom_report.py/3"})
        with urlopen(req, timeout=180) as r, open(tmp, "wb") as fh:
            shutil.copyfileobj(r, fh)
        tmp.chmod(0o755)
        try:
            THEIA_LOCAL.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tmp, THEIA_LOCAL)
            THEIA_LOCAL.chmod(0o755)
            return THEIA_LOCAL
        except Exception:
            return tmp
    except (HTTPError, URLError, TimeoutError, OSError) as e:
        warn(f"CBOMkit-theia no disponible ({e}); se omite el escaneo de material")
        return None


def staged_tree():
    """Copia sólo los ficheros versionados a un directorio temporal.

    theia no tiene exclusiones: sin esto escanea `.venv/`, `node_modules/` y
    demás, y devuelve 250+ certificados de la CA bundle de certifi que no son
    deuda propia. En CI el workspace está limpio, pero localmente no.
    """
    try:
        res = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                             capture_output=True, timeout=120)
        if res.returncode != 0 or not res.stdout:
            return None
        names = [n for n in res.stdout.decode(errors="ignore").split("\0") if n]
        tmp = Path(tempfile.mkdtemp(prefix="cbom-src-"))
        copied = 0
        for rel in names:
            if any(part in SKIP_DIRS for part in Path(rel).parts):
                continue
            src = ROOT / rel
            if not src.is_file() or src.is_symlink():
                continue
            dst = tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dst)
                copied += 1
            except OSError:
                continue
        return tmp if copied else None
    except (OSError, subprocess.SubprocessError):
        return None


def assets_from_theia(binary):
    """Ejecuta `cbomkit-theia dir` sobre el código versionado."""
    target = staged_tree() or ROOT
    cmd = [str(binary), "dir", str(target), "-p", "certificates"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except (subprocess.TimeoutExpired, OSError) as e:
        warn(f"CBOMkit-theia falló al ejecutarse ({e})")
        return [], None
    if res.returncode != 0:
        warn(f"CBOMkit-theia rc={res.returncode}: {(res.stderr or '')[-200:]}")
    try:
        bom = json.loads(res.stdout or "{}")
    except ValueError:
        warn("CBOMkit-theia no devolvió JSON válido")
        return [], None

    out = []
    for comp in bom.get("components", []) or []:
        cp = comp.get("cryptoProperties") or {}
        ast_type = cp.get("assetType") or "unknown"
        name = comp.get("name") or "desconocido"
        cert = cp.get("certificateProperties") or {}
        material = cp.get("relatedCryptoMaterialProperties") or {}
        ap = cp.get("algorithmProperties") or {}
        locs = [o.get("location", "") for o in (comp.get("evidence") or {}).get("occurrences", []) or []]
        locs = [l[len(str(target)) + 1:] if l.startswith(str(target) + "/") else l for l in locs]
        # El material real (claves, certificados) hereda el riesgo de su
        # algoritmo: RSA/ECC -> Shor; AES/ChaCha -> Grover si son cortos.
        probe = " ".join(filter(None, [
            name,
            cert.get("signatureAlgorithmRef", ""),
            material.get("type", ""),
            ap.get("algorithmSuite", ""),
            comp.get("description", ""),
            ap.get("primitive", ""),
        ]))
        level, why = classify(probe)
        if ast_type == "related-crypto-material" and material.get("type") == "token":
            # Tokens/secretos: los cubre gitleaks; no son postura PQC.
            continue
        out.append({
            "name": name,
            "kind": ast_type,
            "level": level,
            "why": why,
            "source": "cbomkit-theia",
            "primitive": ap.get("primitive") or material.get("type", ""),
            "bits": ap.get("parameterSetIdentifier", ""),
            "ocurrences": max(1, len(locs)),
            "files_sample": sorted({l for l in locs if l})[:5],
            "files_total": len({l for l in locs if l}),
        })
    if out:
        print(f"CBOMkit-theia: {len(out)} activos de material criptográfico")
    else:
        print("CBOMkit-theia: sin certificados ni claves en el árbol")
    return out, bom


# --- Fuente 3: inventario estático de respaldo ----------------------------
def static_assets():
    """Recorre el repo buscando firmas criptográficas en código fuente."""
    try:
        listing = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=60
        )
        files = [ROOT / f for f in listing.stdout.split()] if listing.returncode == 0 else []
    except Exception:
        files = []
    if not files:
        files = [p for p in ROOT.rglob("*") if p.is_file()]

    found = {}
    for f in files:
        if f.suffix.lower() not in TEXT_EXT:
            continue
        if any(part in SKIP_DIRS for part in f.parts):
            continue
        try:
            text = f.read_text(errors="ignore")
        except Exception:
            continue
        if len(text) > 2_000_000:
            continue
        rel = str(f.relative_to(ROOT))
        for pattern, _lang, name, kind, hint in SIGNATURES:
            if re.search(pattern, text):
                key = (name, kind)
                if key not in found:
                    level, why = classify(name, hint)
                    found[key] = {
                        "name": name,
                        "kind": kind,
                        "level": level,
                        "why": why,
                        "source": "analisis-estatico",
                        "files": set(),
                        "ocurrences": 0,
                    }
                found[key]["files"].add(rel)
                found[key]["ocurrences"] += 1
    out = []
    for v in found.values():
        files = sorted(v.pop("files"))
        v["files_sample"] = files[:5]
        v["files_total"] = len(files)
        out.append(v)
    return out


# --- CBOM CycloneDX -------------------------------------------------------
def cyclonedx(assets, sources):
    comps = []
    for a in assets:
        kind = a.get("kind") or "algorithm"
        if kind not in ("algorithm", "certificate", "protocol", "related-crypto-material"):
            kind = "algorithm"
        props = {"assetType": kind}
        if kind == "algorithm":
            props["algorithmProperties"] = {
                "primitive": a.get("primitive") or "other",
                "parameterSetIdentifier": str(a.get("bits") or ""),
            }
        comp = {
            "type": "cryptographic-asset",
            "bom-ref": f"cbom-{uuid.uuid5(uuid.NAMESPACE_URL, a['name'] + kind)}",
            "name": a["name"],
            "cryptoProperties": props,
            "properties": [
                {"name": "thempra:quantum-risk", "value": a["level"]},
                {"name": "thempra:source", "value": a["source"]},
            ],
        }
        if a.get("files_total"):
            comp["evidence"] = {"occurrences": [
                {"location": loc} for loc in (a.get("files_sample") or [])[:5]
            ]}
        comps.append(comp)
    meta = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "component": {"type": "application", "name": PRODUCT},
            "tools": [{"name": "cbom_report.py", "version": "3.0"}],
            "properties": [
                {"name": "thempra:posture", "value": "post-quantum"},
                {"name": "thempra:basis", "value": "NIST IR 8547 / CNSA 2.0"},
                {"name": "thempra:sources", "value": ", ".join(sources)},
            ],
        },
        "components": comps,
    }
    return meta


# --- DefectDojo -----------------------------------------------------------
def attach(test_id, cbom_bytes, api):
    """Adjunta el cbom.json al test (`POST /tests/<id>/files/`)."""
    boundary = "----cbomatt" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\ncbom.json\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"cbom.json\"\r\nContent-Type: application/json\r\n\r\n"
    ).encode() + cbom_bytes + f"\r\n--{boundary}--\r\n".encode()
    try:
        api("POST", f"/tests/{test_id}/files/", raw=body,
            ctype=f"multipart/form-data; boundary={boundary}")
        print(f"cbom.json adjuntado al test {test_id}")
    except (HTTPError, URLError, TimeoutError, ValueError) as e:
        warn(f"no se pudo adjuntar cbom.json al test {test_id} ({e})")


def dojo_upload(cbom_bytes):
    if not (DOJO and TOKEN):
        warn("sin DOJO_URL/DOJO_API_TOKEN: el CBOM no se sube a DefectDojo")
        return None

    def api(method, path, payload=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(payload).encode() if payload else None)
        req = Request(
            f"{DOJO}/api/v2{path}",
            data=data,
            method=method,
            headers={"Authorization": f"Token {TOKEN}", "Content-Type": ctype},
        )
        with urlopen(req, timeout=120) as r:
            body = r.read().decode()
            return json.loads(body) if body.strip() else {}

    try:
        found = api("GET", f"/products/?name={PRODUCT}&limit=5")
        prod = next((p for p in found.get("results", []) if p["name"] == PRODUCT), None)
        if not prod:
            types = api("GET", "/product_types/?limit=200")
            ptype = (types.get("results") or [{}])[0].get("id", 1)
            prod = api("POST", "/products/", {
                "name": PRODUCT, "description": "Producto creado por el CI",
                "prod_type": ptype,
            })
            print(f"producto DefectDojo creado: {PRODUCT} (id {prod['id']})")
        pid = prod["id"]

        engs = api("GET", f"/engagements/?product={pid}&limit=200")
        eng = next((e for e in engs.get("results", []) if e["name"] == "CBOM"), None)
        if not eng:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            eng = api("POST", "/engagements/", {
                "name": "CBOM",
                "description": "Inventario criptográfico (postura post-cuántica)",
                "product": pid, "target_start": today, "target_end": today,
                "status": "In Progress", "engagement_type": "CI/CD",
            })
        eid = eng["id"]

        types = api("GET", "/test_types/?name=CycloneDX%20Scan&limit=5")
        tt = next((t["id"] for t in types.get("results", []) if t["name"] == SCAN_TYPE), None)
        if not tt:
            warn(f"test type '{SCAN_TYPE}' no existe en DefectDojo")
            return None

        boundary = "----cbom" + uuid.uuid4().hex
        parts = []
        for k, v in (("scan_type", SCAN_TYPE), ("engagement", str(eid)),
                     ("test_title", TEST_TITLE), ("active", "true"),
                     ("verified", "false"), ("minimum_severity", "Info")):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n")
        if COMMIT:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"commit_hash\"\r\n\r\n{COMMIT}\r\n")
        if BRANCH:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"branch_tag\"\r\n\r\n{BRANCH}\r\n")
        head = "".join(parts).encode()
        filepart = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"cbom.json\"\r\nContent-Type: application/json\r\n\r\n"
        ).encode()
        body = head + filepart + cbom_bytes + f"\r\n--{boundary}--\r\n".encode()
        res = api("POST", "/import-scan/", raw=body,
                  ctype=f"multipart/form-data; boundary={boundary}")
        test_id = res.get("test")
        print(f"CBOM subido a DefectDojo: test {test_id} en engagement {eid} ({PRODUCT})")
        # `import-scan` de CycloneDX devuelve 0 findings (los activos criptográficos
        # no son vulnerabilidades), así que el inventario se adjunta al test para
        # que quede consultable y descargable desde DefectDojo.
        if test_id:
            attach(test_id, cbom_bytes, api)
        return res
    except (HTTPError, URLError, TimeoutError, ValueError) as e:
        detail = ""
        if isinstance(e, HTTPError):
            try:
                detail = e.read().decode()[:300]
            except Exception:
                pass
        warn(f"subida a DefectDojo falló ({e}) {detail}")
        return None


def main():
    if os.environ.get("CBOM_SCAN", "on").lower() in ("off", "0", "false"):
        print("CBOM desactivado por CBOM_SCAN=off")
        return 0
    if not ROOT.is_dir():
        warn(f"CBOM_ROOT no existe: {ROOT}")
        return 0

    sources = []
    assets = []

    plugin_path, plugin_bom = find_plugin_cbom()
    if plugin_bom:
        got = assets_from_plugin(plugin_bom)
        print(f"Fuente 1 — plugin sonar-cryptography: {plugin_path} ({len(got)} activos)")
        assets += got
        sources.append("sonar-cryptography")

    binary = theia_binary()
    if binary:
        got, _bom = assets_from_theia(binary)
        assets += got
        if got:
            sources.append("cbomkit-theia")

    static = static_assets()
    print(f"Fuente 3 — análisis estático: {len(static)} activos")
    assets += static
    if static:
        sources.append("analisis-estatico")

    # Dedup por (nombre normalizado, tipo), conservando el peor nivel.
    order = {"broken": 0, "shor": 1, "grover": 2, "ok": 3}
    merged = {}
    for a in assets:
        key = (norm(a["name"]), a.get("kind") or "algorithm")
        cur = merged.get(key)
        if not cur:
            merged[key] = a
            continue
        if order[a["level"]] < order[cur["level"]]:
            a["source"] = f"{cur['source']}+{a['source']}"
            merged[key] = a
        else:
            cur.setdefault("files_total", 0)
            cur["files_total"] = max(cur.get("files_total") or 0, a.get("files_total") or 0)
            cur["ocurrences"] = (cur.get("ocurrences") or 0) + (a.get("ocurrences") or 0)
    assets = list(merged.values())

    if not assets:
        print("Sin activos criptográficos detectados. No se genera CBOM.")
        return 0

    assets.sort(key=lambda a: (order[a["level"]], a["name"]))

    print(f"\nInventario criptográfico de {PRODUCT} ({len(assets)} activos):")
    print(f"{'activo':34} {'riesgo':8} {'fuente':34} detalle")
    for a in assets:
        extra = (f"{a['files_total']} ficheros" if a.get("files_total")
                 else a.get("primitive", ""))
        print(f"{a['name'][:33]:34} {a['level']:8} {a['source'][:33]:34} {extra}")
        if a["level"] in ("broken", "shor"):
            warn(f"{a['name']} — {a['why']}. Migrar a PQC (ML-KEM/ML-DSA/SLH-DSA) o a simétrico >=256 bits")

    counts = {k: sum(1 for a in assets if a["level"] == k) for k in order}
    print(f"\nResumen: ROTO={counts['broken']} SHOR={counts['shor']} "
          f"GROVER={counts['grover']} OK={counts['ok']}")

    bom = cyclonedx(assets, sources)
    out = ROOT / "cbom.json"
    bom_bytes = json.dumps(bom, indent=2).encode()
    out.write_bytes(bom_bytes)
    print(f"CBOM escrito: {out} ({len(bom_bytes)} B, {len(bom['components'])} componentes)")

    dojo_upload(bom_bytes)

    severe = counts["broken"] + counts["shor"]
    if ENFORCE and severe:
        print(f"::error title=CBOM::CBOM_ENFORCE=true y {severe} activos roto/vulnerables a Shor")
        return 1
    if severe:
        print(f"{severe} activos requieren migración PQC (no bloqueante: CBOM_ENFORCE=false)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
