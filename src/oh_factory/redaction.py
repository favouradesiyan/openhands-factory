"""Presentation redaction, including environments from earlier runner processes."""

import hashlib
import json
import re
from collections import OrderedDict
from threading import Lock

from openhands.sdk.utils.redact import is_secret_key, redact_text_secrets, redact_url_credentials_in_text


_USAGE_FIELDS = frozenset({"prompt_tokens", "completion_tokens", "cache_read_tokens",
                           "cache_write_tokens", "reasoning_tokens"})
MAX_TEXT = 8192
MAX_RESPONSE_TEXT = 262144
MAX_FINGERPRINT_WINDOWS = 262144
OMITTED = '[Content omitted: dashboard redaction limit]'


class RedactionCache:
    """Bounded, shared sanitized strings; keys never retain raw content."""

    def __init__(self):
        self.values = OrderedDict()
        self.lock = Lock()
        self.size = 0
        self.policy = None

    def activate(self, policy):
        with self.lock:
            if self.policy != policy:
                self.values.clear()
                self.size = 0
                self.policy = policy

    def get(self, key):
        with self.lock:
            if key in self.values:
                self.values.move_to_end(key)
                return self.values[key]

    def put(self, key, value):
        with self.lock:
            if key[0] != self.policy:
                return  # An older concurrent request must not refill an invalidated cache.
            previous = self.values.pop(key, '')
            self.size -= len(previous)
            self.values[key] = value
            self.size += len(value)
            while len(self.values) > 512 or self.size > 4 * 1024 * 1024:
                self.size -= len(self.values.popitem(last=False)[1])


def fingerprints(environments):
    # Keep no values or variable names. Include short and opaque values too.
    # Known public shell settings are not credentials. Unknown names and all
    # credential-like settings still have no length cutoff.
    public = {"SHLVL": {str(n) for n in range(100)},
              "PAGER": {"cat", "less", "more"}, "GH_PAGER": {"cat", "less", "more"},
              "GIT_PAGER": {"cat", "less", "more"}, "EDITOR": {"vi", "vim", "nano", "code"}}
    for name in ("CI", "CODEX_CI", "CODEX_MANAGED_BY_NPM", "COLOR", "NO_COLOR", "PYTHONUTF8",
                 "OPENHANDS_SUPPRESS_BANNER", "CLAUDE_CODE_CHILD_SESSION",
                 "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS", "CLAUDE_CODE_SESSION_ATTENDED",
                 "COREPACK_ENABLE_AUTO_PIN", "MallocNanoZone", "OSLogRateLimit", "XPC_FLAGS",
                 "NoDefaultCurrentDirectoryInExePath", "npm_config_allow_scripts"):
        public[name] = {"0", "1", "true", "false"}
    public["npm_lifecycle_event"] = {"run", "start", "test", "exec", "env"}
    values = {v for env in environments for k, v in env.items()
              if v and v not in public.get(k, set())}
    for value in tuple(values):
        try:
            parsed = json.loads(value)
        except ValueError:
            continue
        if isinstance(parsed, (dict, list)):
            # Match decoded credentials regardless of whitespace or object key order.
            values.add(json.dumps(parsed, sort_keys=True, separators=(',', ':')))
    values |= {json.dumps(v)[1:-1] for v in values}
    return {(len(v), hashlib.sha256(v.encode()).hexdigest()) for v in values}


class Redactor:
    def __init__(self, hashes=(), environments=(), *, cache=None):
        self.hashes = {}
        self.policy = frozenset(set(hashes) | fingerprints(environments))
        for length, digest in self.policy:
            self.hashes.setdefault(length, set()).add(digest)
        self.cache = cache if cache is not None else RedactionCache()
        self.cache.activate(self.policy)
        self.remaining_text = MAX_RESPONSE_TEXT
        self.remaining_windows = MAX_FINGERPRINT_WINDOWS
        self.omissions = 0

    def _string(self, value, mode, sanitize):
        # Omit whole values: cutting raw text could split a credential or its header.
        if len(value) > min(MAX_TEXT, self.remaining_text):
            self.omissions += 1
            return OMITTED
        self.remaining_text -= len(value)
        key = (self.policy, mode, len(value), hashlib.sha256(value.encode()).hexdigest())
        cached = self.cache.get(key) if len(value) >= 128 else None
        if cached is not None:
            return cached
        omissions = self.omissions
        result = sanitize(value)
        if len(value) >= 128 and self.omissions == omissions:
            self.cache.put(key, result)
        return result

    def _mask_fingerprints(self, value, *, json_values=False):
        work = sum(max(0, len(value) - length + 1) for length in self.hashes)
        if work > self.remaining_windows:
            self.omissions += 1
            return json.dumps(OMITTED) if json_values else OMITTED
        self.remaining_windows -= work
        spans = []
        # Error prefixes and log prose can contain JSON without being JSON themselves.
        decoder = json.JSONDecoder()
        for match in re.finditer(r'[\[{]', value):
            try:
                parsed, end = decoder.raw_decode(value, match.start())
            except ValueError:
                continue
            encoded = json.dumps(parsed, sort_keys=True, separators=(',', ':'))
            if hashlib.sha256(encoded.encode()).hexdigest() in self.hashes.get(len(encoded), ()):
                spans.append((match.start(), end))
        for length, hashes in self.hashes.items():
            for i in range(len(value) - length + 1):
                if hashlib.sha256(value[i:i + length].encode()).hexdigest() in hashes:
                    spans.append((i, i + length))
        # Merge before replacement, so overlapping environment values cannot leak.
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        strings = list(re.finditer(r'"(?:\\.|[^"\\])*"', value)) if json_values else []
        for start, end in reversed(merged):
            replacement = '[REDACTED]'
            # A credential can be a JSON object/array/number, or text inside a string.
            if json_values and not any(s.start() < start and end < s.end() for s in strings):
                replacement = json.dumps(replacement)
            value = value[:start] + replacement + value[end:]
        return value

    def text(self, value):
        return self._string(value, 'text', self._text)

    def _text(self, value):
        # Decode complete JSON fragments before masking can break their escaping.
        decoder = json.JSONDecoder()
        end = 0
        fragments = []
        for match in re.finditer(r'[\[{]', value):
            if match.start() < end:
                continue
            try:
                parsed, stop = decoder.raw_decode(value, match.start())
            except ValueError:
                continue
            cleaned = self.clean(parsed)
            fragments.append(value[end:match.start()])
            fragments.append(json.dumps(cleaned) if cleaned != parsed else value[match.start():stop])
            end = stop
        value = ''.join(fragments) + value[end:]
        value = self._mask_fingerprints(value)
        value = redact_url_credentials_in_text(value)
        # Preserve the SDK's multiline assignment masking before consuming headers.
        value = redact_text_secrets(value)
        # Mask the whole header before assignment redaction can remove its scheme.
        value = re.sub(
            r'(?i)(\b(?:authorization|(?:set-)?cookie)["\x27]?[^\S\r\n]*[:=][^\S\r\n]*)'
            r'("[^"\r\n]*"|\x27[^\x27\r\n]*\x27|[^\r\n]*)'
            r'(?:\r?\n[ \t]+[^\r\n]*)*',
            r'\1[REDACTED]', value,
        )
        value = re.sub(
            r'(?i)(\b(?:[\w-]*(?:secret|password|api[_-]?key)[\w-]*|'
            r'[\w-]*token|authorization)["\x27]?\s*[:=]\s*)'
            r'("[^"\n]*"|\x27[^\x27\n]*\x27|[^\s"\x27,;}]+)',
            r'\1[REDACTED]', value,
        )
        return re.sub(r'(?i)\b(Bearer|Basic)\s+[A-Za-z0-9+/=._-]+', r'\1 [REDACTED]', value)

    def clean(self, value, *, redact_keys=True):
        if isinstance(value, str):
            return self._string(value, 'clean', self._clean_string)
        if isinstance(value, (dict, list)):
            # Keep matching fingerprints captured before canonical forms were added.
            for encoded in (json.dumps(value), json.dumps(value, sort_keys=True, separators=(',', ':'))):
                if hashlib.sha256(encoded.encode()).hexdigest() in self.hashes.get(len(encoded), ()):
                    return '[REDACTED]'
        if isinstance(value, list):
            return [self.clean(v, redact_keys=redact_keys) for v in value]
        if isinstance(value, dict):
            result = {}
            for k, v in value.items():
                # Token usage is public numeric data; credential strings are never exempt.
                usage = (k in _USAGE_FIELDS and (v is None or type(v) in (int, float))) or (
                    k == "tokens" and (v is None or isinstance(v, dict) and all(
                        name in _USAGE_FIELDS and (count is None or type(count) in (int, float))
                        for name, count in v.items())))
                sensitive = k.lower() in {"environment", "env", "credentials"} or is_secret_key(k)
                result[self.text(k) if redact_keys else k] = (
                    '[REDACTED]' if sensitive and not usage else self.clean(v, redact_keys=redact_keys))
            return result
        if value is None or isinstance(value, (bool, int, float)):
            # JSON decoding must not let numeric or other scalar secrets bypass masking.
            encoded = json.dumps(value)
            if self.text(encoded) != encoded:
                return '[REDACTED]'
        return value

    def _clean_string(self, value):
        # Decoding a JSON-valued credential would discard its whole-value fingerprint.
        if hashlib.sha256(value.encode()).hexdigest() in self.hashes.get(len(value), ()):
            return '[REDACTED]'
        if value.lstrip().startswith(('{', '[')):
            try:
                # Mask embedded credentials while their original spans still exist.
                omissions = self.omissions
                masked = self._mask_fingerprints(value, json_values=True)
                if self.omissions != omissions:
                    return OMITTED
                parsed = json.loads(masked)
            except ValueError:
                pass
            else:
                cleaned = self.clean(parsed)
                return cleaned if cleaned == '[REDACTED]' else json.dumps(cleaned)
        return self._text(value)
