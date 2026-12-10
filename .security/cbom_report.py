#!/usr/bin/env python3
"""Informe CBOM + postura post-cuántica y subida a DefectDojo.

Lo invoca el workflow de seguridad justo después del paso de SonarQube.

Dos fuentes de inventario, en este orden:
  1. `cbom.json` del plugin `sonar-cryptography` (SonarQube plugin key `crypto`).
     Se genera si el quality profile del lenguaje tiene activa la regla
     "Cryptographic Inventory (CBOM)" y el repo declara
     `sonar.cryptoScanner.cbom=cbom`. Cubre usos de la librería `cryptography`,
     `javax.crypto` y `System.Security.Cryptography`.
  2. Inventario de respaldo por análisis estático: busca uso de criptografía en
     la biblioteca estándar y en APIs nativas (hashlib, hmac, ssl, pbkdf2,
     node:crypto, Go crypto/*, javax.crypto, System.Security, Dart crypto).
     El plugin no detecta stdlib (pbkdf2_hmac, hmac.new, ssl.SSLContext), y sin
     esto la mayoría de repos quedaría con CBOM vacío y el análisis cuántico no
     aportaría nada.

Qué hace:
  1. Reúne los activos (plugin + respaldo), sin duplicar.
  2. Clasifica cada uno por riesgo cuántico (NIST IR 8547 / CNSA 2.0):
     ROTO (MD5/SHA-1/DES/RC4...), SHOR (RSA/ECC/DH/DSA/EdDSA...),
     GROVER (simétricos <=128 bits), OK.
  3. Emite ::warning por hallazgo y una tabla de resumen en el run.
  4. Sube el CBOM (CycloneDX 1.6) a DefectDojo como "CycloneDX Scan",
     test_title "CBOM", de modo que el inventario queda versionado junto al
     resto de hallazgos.
  5. Corta el job sólo si CBOM_ENFORCE=true y hay activos ROTO o SHOR.

Variables: DOJO_URL, DOJO_API_TOKEN, PROJECT_KEY, COMMIT_SHA (opt),
BRANCH (opt), CBOM_ENFORCE ('true' para cortar), CBOM_SCAN=off para omitir.

Salida: exit 0 salvo CBOM_ENFORCE=true con hallazgos graves. Nunca rompe el
job por un fallo de red al subir a DefectDojo (se degrada a warning).
"""
import json
import os
import re
import sys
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
SCAN_TYPE = "CycloneDX Scan"
TEST_TITLE = "CBOM"
ROOT = Path(os.environ.get("CBOM_ROOT", ".")).resolve()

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

# Señales de criptografía por lenguaje -> (nombre, categoría, riesgo base)
# (regex, lang, name, kind, quantum_hint)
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
        if data.get("components"):
            return c, data
    return None, None


def assets_from_plugin(bom):
    out = []
    for comp in bom.get("components", []):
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


# --- Fuente 2: inventario estático de respaldo ----------------------------
def static_assets():
    """Recorre el repo buscando firmas criptográficas en código fuente."""
    try:
        import subprocess
        listing = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, timeout=60
        )
        files = [ROOT / f for f in listing.stdout.split()] if listing.returncode == 0 else []
    except Exception:
        files = []
    if not files:
        files = [p for p in ROOT.rglob("*") if p.is_file()]

    # (name, kind, files-set) para deduplicar por activo, no por uso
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
def cyclonedx(assets, plugin_bom):
    comps = []
    for a in assets:
        comp = {
            "type": "cryptographic-asset",
            "bom-ref": f"cbom-{uuid.uuid5(uuid.NAMESPACE_URL, a['name'] + a['kind'])}",
            "name": a["name"],
            "cryptoProperties": {
                "assetType": "algorithm",
                "algorithmProperties": {
                    "primitive": a.get("primitive") or a["kind"],
                    "parameterSetIdentifier": str(a.get("bits") or ""),
                },
            },
        }
        comps.append(comp)
    meta = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "component": {"type": "application", "name": PRODUCT},
            "tools": [{"name": "cbom_report.py", "version": "2.0"}],
            "properties": [
                {"name": "thempra:posture", "value": "post-quantum"},
                {"name": "thempra:basis", "value": "NIST IR 8547 / CNSA 2.0"},
            ],
        },
        "components": comps,
    }
    if plugin_bom and plugin_bom.get("metadata"):
        meta["metadata"]["tools"].append({"name": "sonar-cryptography"})
    return meta


# --- DefectDojo -----------------------------------------------------------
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
        # producto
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

        # engagement CBOM persistente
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
        print(f"CBOM subido a DefectDojo: test {res.get('test')} en engagement {eid} ({PRODUCT})")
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

    plugin_path, plugin_bom = find_plugin_cbom()
    assets = assets_from_plugin(plugin_bom) if plugin_bom else []
    if plugin_bom:
        print(f"Inventario del plugin: {plugin_path} ({len(assets)} activos)")
    else:
        print("Sin cbom.json del plugin; inventario por análisis estático")

    static = static_assets()
    known = {norm(a["name"]) for a in assets}
    added = [a for a in static if norm(a["name"]) not in known]
    assets += added

    if not assets:
        print("Sin activos criptográficos detectados. No se genera CBOM.")
        return 0

    order = {"broken": 0, "shor": 1, "grover": 2, "ok": 3}
    assets.sort(key=lambda a: (order[a["level"]], a["name"]))

    print(f"\nInventario criptográfico de {PRODUCT} ({len(assets)} activos):")
    print(f"{'activo':34} {'riesgo':8} {'fuente':18} detalle")
    for a in assets:
        extra = a.get("files_total") and f"{a['files_total']} ficheros" or a.get("primitive", "")
        print(f"{a['name'][:33]:34} {a['level']:8} {a['source']:18} {extra}")
        if a["level"] in ("broken", "shor"):
            warn(f"{a['name']} — {a['why']}. Migrar a PQC (ML-KEM/ML-DSA/SLH-DSA) o a simétrico >=256 bits")

    counts = {k: sum(1 for a in assets if a["level"] == k) for k in order}
    print(f"\nResumen: ROTO={counts['broken']} SHOR={counts['shor']} "
          f"GROVER={counts['grover']} OK={counts['ok']}")

    bom = cyclonedx(assets, plugin_bom)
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
