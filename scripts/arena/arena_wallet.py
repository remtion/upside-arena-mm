"""Local profile storage and agent-only signing for Arena."""

from contextlib import contextmanager
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import time

# Public metadata access never imports a signing dependency or unlocks the vault.
import arena_protocol as protocol

from arena_api import CAMPAIGN, CHAIN, ENVIRONMENTS, Rejected, canonical, check_agent_action, need, profile_root


def private_read(path, limit=65536):
    def checked(s):
        need(
            stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1
            and stat.S_IMODE(s.st_mode) == 0o600 and s.st_size <= limit,
            "unsafe-local-file",
        )
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

    path = Path(path)
    need(path.name and ".." not in path.parts, "unsafe-local-file")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(path.anchor or ".", flags | os.O_DIRECTORY)
    try:
        for part in path.parent.parts:
            if part == path.anchor:
                continue
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        before = checked(os.stat(path.name, dir_fd=directory, follow_symlinks=False))
        fd = os.open(path.name, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as f:
            need(checked(os.fstat(fd)) == before, "local-file-changed")
            data = f.read(limit + 1)
            need(len(data) == before[2] and checked(os.fstat(fd)) == before, "local-file-changed")
            need(checked(os.stat(path.name, dir_fd=directory, follow_symlinks=False)) == before,
                 "local-file-changed")
            return data
    except OSError:
        raise Rejected("unsafe-local-file") from None
    finally:
        os.close(directory)


@contextmanager
def local_publication():
    """Defer the CLI alarm only while committing or removing a local file."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class Vault:
    def __init__(self, path, *, create=True):
        self.path = Path(path).expanduser()
        if create and not self.path.exists():
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        s = self.path.lstat()
        need(
            stat.S_ISDIR(s.st_mode)
            and not stat.S_ISLNK(s.st_mode)
            and s.st_uid == os.getuid()
            and stat.S_IMODE(s.st_mode) == 0o700,
            "unsafe-state-directory",
        )

    def load(self, name):
        return json.loads(private_read(self.path / name), object_pairs_hook=protocol._no_duplicate_keys)

    def has(self, name):
        return (self.path / name).exists()

    def save(self, name, value):
        self._save(name, value, False)

    def reserve_nonce(self, address, timestamp):
        """Lock order: profile, then local environment/chain/signer."""
        env = self.load("scope.json")["environment"]
        self.scope(env, readonly=True)
        address = protocol._address(address)
        root = Vault(profile_root(env) / f".nonces-{CHAIN}")
        shared = Vault(root.path / address)
        profile = hashlib.sha256(os.fsencode(self.path.resolve())).hexdigest()
        imported = f"imported-{profile}.json"
        with shared.lock():
            migrate = not shared.has(imported)
            if shared.has("watermark.json"):
                previous = shared.load("watermark.json")["nonce"]
            else:
                need(migrate, "missing-nonce-watermark")
                previous = 0
            need(type(previous) is int and 0 <= previous < protocol.I64_MAX, "invalid-nonce-watermark")
            # Each profile can bring older independent state, even if another
            # profile already initialized this signer. Legacy sends lack signer IDs.
            if migrate:
                legacy = f"nonce-{address}.json"
                for path in chain(self.path.glob(legacy), self.path.glob("sent-*.json")):
                    value = self.load(path.name)["nonce"]
                    need(type(value) is int and 0 <= value < protocol.I64_MAX, "invalid-nonce-watermark")
                    previous = max(previous, value)
            nonce = max(timestamp, previous + 1)
            shared._save("watermark.json", {"nonce": nonce}, True)
            if migrate:
                # A deadline between these writes only repeats the max scan.
                shared.save(imported, {"nonce": nonce})
            return nonce

    @local_publication()
    def consume_preview(self, name):
        (self.path / name).unlink()
        self.sync_directory()

    def sync_directory(self):
        fd = os.open(self.path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @local_publication()
    def _save(self, name, value, replace):
        temp = self.path / (".new-" + secrets.token_hex(8))
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(canonical(value))
                f.flush()
                os.fsync(f.fileno())
            if replace:
                os.replace(temp, self.path / name)
            else:
                os.link(temp, self.path / name, follow_symlinks=False)
        finally:
            temp.unlink(missing_ok=True)
            self.sync_directory()

    @contextmanager
    def lock(self):
        p = self.path / "run.lock"
        fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            s = os.fstat(fd)
            need(
                stat.S_ISREG(s.st_mode)
                and s.st_uid == os.getuid()
                and s.st_nlink == 1
                and stat.S_IMODE(s.st_mode) == 0o600,
                "unsafe-lock",
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("another-operation-running") from None
            yield
        finally:
            os.close(fd)

    def scope(self, env, readonly=False):
        expected = {
            "environment": env,
            "gatewayOrigin": "https://" + ENVIRONMENTS[env],
            "chainId": CHAIN,
            "campaignId": CAMPAIGN,
        }
        if self.has("scope.json"):
            saved = self.load("scope.json")
            # Accept the previous Dev origin only for an otherwise identical scope.
            # The saved value never selects the network destination.
            legacy_dev = env == "dev" and saved == dict(expected, gatewayOrigin="https://dev.upsidemax.xyz")
            need(saved == expected or legacy_dev, "state-environment-conflict")
        else:
            # A legacy/partially initialized vault has no provable environment. No inference.
            need(
                not readonly and not any(p.name != "run.lock" for p in self.path.iterdir()),
                "unscoped-state-review-required",
            )
            self.save("scope.json", expected)

    def check_version(self):
        # Old profiles may hold both owner and agent material. Never unlock or replace them.
        need(not any(self.path.glob("intent-*.json")) and not self.has("unlock.json"), "legacy-profile")
        if self.has("vault.json"):
            need(self.load("vault.json").get("version") == 2, "legacy-profile")

    def profile(self):
        self.check_version()
        self.scope("dev", readonly=True)
        need(self.has("vault.json"), "saved-entry-not-found")
        return self.load("vault.json")["profile"]

    def store_agent(self, profile, secret, password):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

        record = {"version": 2, "profile": profile}
        if secret is not None:
            salt = secrets.token_bytes(16)
            nonce = secrets.token_bytes(12)
            key = Scrypt(salt=salt, length=32, n=16384, r=8, p=1).derive(password.encode())
            cipher = AESGCM(key).encrypt(nonce, bytes.fromhex(secret), canonical(profile))
            record.update(salt=salt.hex(), nonce=nonce.hex(), ciphertext=cipher.hex())
        self.save("vault.json", record)

    def decrypt(self, password):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

        x = self.load("vault.json")
        need(x.get("version") == 2, "legacy-profile")
        need("ciphertext" in x, "agent-adapter-required")
        try:
            key = Scrypt(salt=bytes.fromhex(x["salt"]), length=32, n=16384, r=8, p=1).derive(password.encode())
            return AESGCM(key).decrypt(
                bytes.fromhex(x["nonce"]), bytes.fromhex(x["ciphertext"]), canonical(x["profile"])
            ).hex()
        except Exception:
            raise Rejected("vault-unlock-failed") from None


def vault_password(path):
    need(path, "passphrase-file-required")
    try:
        password = private_read(path, 4096).decode().rstrip("\r\n")
    except (OSError, UnicodeError):
        raise Rejected("invalid-passphrase-file") from None
    need(len(password) >= 12 and "\n" not in password and "\r" not in password, "invalid-passphrase-file")
    need("ARENA_AGENT_KEY=" not in password and "ARENA_OWNER_KEY=" not in password, "invalid-passphrase-file")
    return password


def local_env(path):
    raw = private_read(path, 16384)
    need(b"ARENA_OWNER_KEY" not in raw, "owner-key-not-supported")
    match = re.fullmatch(rb"ARENA_AGENT_KEY=0x([0-9a-fA-F]{64})(?:\r?\n)?", raw)
    need(match, "invalid-agent-file")
    from eth_keys.constants import SECPK1_N

    need(0 < int(match[1], 16) < SECPK1_N, "invalid-agent-key")
    return match[1].decode("ascii")


class Signer:
    def __init__(self, secret=None, address=None, command=None, env=None):
        from eth_keys import keys

        self.key = keys.PrivateKey(bytes.fromhex(secret)) if secret else None
        self.address = self.key.public_key.to_address() if self.key else protocol._address(address)
        self.command = command
        self.env = env

    def sign(self, typed, digest, action, *, end=None):
        check_agent_action(action)
        from eth_keys import keys

        if self.key:
            s = self.key.sign_msg_hash(digest)
        else:
            # External local wallet adapter receives only typed public intent; never a key.
            request = canonical(
                {
                    "method": "eth_signTypedData_v4",
                    "address": self.address,
                    "typedData": typed,
                    "environment": self.env,
                    "gatewayOrigin": "https://" + ENVIRONMENTS[self.env] if self.env else None,
                    "unsignedActionPreview": action,
                }
            )
            # Adapter argv contains no secrets; cap output and reap its entire process group.
            end = min(end if end is not None else float("inf"), time.monotonic() + 30)
            need(end > time.monotonic(), "wallet-signing-timeout")
            p = subprocess.Popen(
                [self.command],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env={k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ},
                bufsize=0,
            )
            output = bytearray()
            try:
                os.set_blocking(p.stdin.fileno(), False)
                pending = memoryview(request)
                with selectors.DefaultSelector() as sel:
                    sel.register(p.stdin, selectors.EVENT_WRITE)
                    sel.register(p.stdout, selectors.EVENT_READ)
                    while sel.get_map():
                        left = end - time.monotonic()
                        need(left > 0, "wallet-signing-timeout")
                        events = sel.select(left)
                        need(events, "wallet-signing-timeout")
                        for key, _ in events:
                            if key.fileobj is p.stdin:
                                try:
                                    pending = pending[os.write(key.fd, pending):]
                                except BlockingIOError:
                                    continue
                                if not pending:
                                    sel.unregister(p.stdin)
                                    p.stdin.close()
                            else:
                                chunk = os.read(key.fd, 4097 - len(output))
                                if not chunk:
                                    sel.unregister(p.stdout)
                                output.extend(chunk)
                                need(len(output) <= 4096, "wallet-output-too-large")
                status = p.wait(timeout=max(0, end - time.monotonic()))
                need(status == 0, "wallet-signing-failed")
            except subprocess.TimeoutExpired:
                raise Rejected("wallet-signing-timeout") from None
            finally:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if p.stdin and not p.stdin.closed:
                    p.stdin.close()
                p.stdout.close()
                p.wait()
            row = json.loads(output, object_pairs_hook=protocol._no_duplicate_keys)
            raw = bytes.fromhex(row["signature"].removeprefix("0x"))
            need(len(raw) == 65, "wallet-signature-shape")
            v = raw[64]
            s = keys.Signature(raw[:64] + bytes([v - 27 if v in (27, 28) else v]))
        need(
            s.recover_public_key_from_msg_hash(digest).to_address() == self.address,
            "wallet-signer-mismatch",
        )
        return {"r": f"0x{s.r:064x}", "s": f"0x{s.s:064x}", "v": s.v + 27}


def envelope(signer, action, nonce, *, end=None):
    from eth_utils import keccak

    domain = {"name": "Exchange", "version": "1", "chainId": CHAIN, "verifyingContract": "0x" + "0" * 40}
    dt = [
        {"name": n, "type": t}
        for n, t in [
            ("name", "string"),
            ("version", "string"),
            ("chainId", "uint256"),
            ("verifyingContract", "address"),
        ]
    ]
    dh = keccak(
        keccak(text=protocol.DOMAIN_TYPE)
        + keccak(text="Exchange")
        + keccak(text="1")
        + protocol._word(CHAIN)
        + bytes(32)
    )
    check_agent_action(action)
    primary = "Agent"
    fields = [("source", "string"), ("actionHash", "bytes32")]
    ah = keccak(canonical(action) + nonce.to_bytes(8, "big"))
    message = {"source": "b", "actionHash": "0x" + ah.hex()}
    sh = keccak(keccak(text="Agent(string source,bytes32 actionHash)") + keccak(text="b") + ah)
    typed = {
        "types": {"EIP712Domain": dt, primary: [{"name": n, "type": t} for n, t in fields]},
        "primaryType": primary,
        "domain": domain,
        "message": message,
    }
    return {
        "action": action,
        "nonce": nonce,
        "signature": signer.sign(typed, keccak(b"\x19\x01" + dh + sh), action, end=end),
    }
