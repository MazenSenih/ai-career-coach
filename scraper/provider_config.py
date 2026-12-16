"""Optional Apify settings and secrets, kept outside career workspaces."""

from dataclasses import asdict, dataclass
import importlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile


class ConfigError(ValueError):
    """An actionable configuration error whose message contains no secrets."""


@dataclass(frozen=True)
class Limits:
    max_results: int = 25
    max_charge_usd: float = 1.0
    timeout_seconds: int = 300
    posted_within: str = "7d"

    def __post_init__(self):
        if type(self.max_results) is not int or not 1 <= self.max_results <= 1000:
            raise ConfigError("max_results must be an integer from 1 to 1000.")
        try:
            valid_charge = (type(self.max_charge_usd) in (int, float)
                            and math.isfinite(self.max_charge_usd) and self.max_charge_usd > 0)
        except OverflowError:
            valid_charge = False
        if not valid_charge:
            raise ConfigError("max_charge_usd must be a positive finite amount.")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 3600:
            raise ConfigError("timeout_seconds must be an integer from 1 to 3600.")
        if self.posted_within not in ("1d", "7d", "30d"):
            raise ConfigError("posted_within must be 1d, 7d, or 30d.")

    def to_dict(self):
        return asdict(self)


def config_path(config_dir=None):
    """Return the settings path; an explicit directory is useful for tests."""
    if config_dir is not None:
        return Path(config_dir) / "apify.json"
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        value = os.environ.get("APPDATA", "")
        base = Path(value) if value else Path.home() / "AppData" / "Roaming"
    else:
        value = os.environ.get("XDG_CONFIG_HOME", "")
        base = Path(value) if value and Path(value).is_absolute() else Path.home() / ".config"
    return base / "ai-career-coach" / "apify.json"


def _validated_limits(value):
    if isinstance(value, Limits):
        return value
    if not isinstance(value, dict):
        raise ConfigError("The saved Apify limits must be an object.")
    try:
        return Limits(**value)
    except TypeError:
        raise ConfigError("The saved Apify limits contain unsupported settings.") from None


def load_settings(config_dir=None):
    """Read nonsecret settings only; this never imports or probes keyring."""
    path = config_path(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"enabled": False, "limits": Limits().to_dict()}
    except (OSError, ValueError):
        raise ConfigError("Cannot read Apify settings. Repair or remove the user settings file.") from None
    if (not isinstance(data, dict) or set(data) != {"enabled", "limits"}
            or type(data.get("enabled")) is not bool):
        raise ConfigError("Invalid Apify settings. Expected enabled and limits only.")
    return {"enabled": data["enabled"], "limits": _validated_limits(data["limits"]).to_dict()}


def save_settings(enabled, limits, config_dir=None):
    if type(enabled) is not bool:
        raise ConfigError("enabled must be a boolean.")
    data = {"enabled": enabled, "limits": _validated_limits(limits).to_dict()}
    path = config_path(config_dir)
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".apify-", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        raise ConfigError("Cannot save Apify settings in the user configuration directory.") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


_SERVICE = "ai-career-coach.apify"
_ACCOUNT = "api-token"
_NATIVE_BACKENDS = {
    ("keyring.backends.macOS", "Keyring"),
    ("keyring.backends.Windows", "WinVaultKeyring"),
    ("keyring.backends.SecretService", "Keyring"),
    ("keyring.backends.kwallet", "DBusKeyring"),
    ("keyring.backends.kwallet", "DBusKeyringKWallet4"),
    ("keyring.backends.kwallet", "DBusKeyringKWallet5"),
}
_KEYRING_HELP = ("Native credential storage is unavailable or locked. Unlock your OS credential "
                 "store, install the optional keyring dependency, or set APIFY_TOKEN in your "
                 "local environment. No plaintext fallback is used.")


def _native_backend():
    try:
        keyring = importlib.import_module("keyring")
        backend = keyring.get_keyring()
        identity = (type(backend).__module__, type(backend).__name__)
        if identity not in _NATIVE_BACKENDS:
            raise ConfigError(_KEYRING_HELP)
        return backend
    except Exception:
        raise ConfigError(_KEYRING_HELP) from None


def _validate_token(token):
    if (not isinstance(token, str) or not token.strip() or len(token) > 4096
            or any(char.isspace() for char in token) or not token.isascii()):
        raise ConfigError("The Apify token is empty or invalid. Set a valid token locally.")
    return token


def get_token():
    """An environment override avoids even importing the native credential library."""
    if "APIFY_TOKEN" in os.environ:
        return _validate_token(os.environ["APIFY_TOKEN"])
    backend = _native_backend()
    try:
        token = backend.get_password(_SERVICE, _ACCOUNT)
    except Exception:
        raise ConfigError(_KEYRING_HELP) from None
    return _validate_token(token) if token is not None else None


def set_token(token):
    token = _validate_token(token)
    backend = _native_backend()
    try:
        backend.set_password(_SERVICE, _ACCOUNT, token)
    except Exception:
        raise ConfigError(_KEYRING_HELP) from None


def delete_token():
    """Delete the saved credential only; environment overrides are never modified."""
    backend = _native_backend()
    try:
        if backend.get_password(_SERVICE, _ACCOUNT) is not None:
            backend.delete_password(_SERVICE, _ACCOUNT)
    except Exception:
        raise ConfigError(_KEYRING_HELP) from None
