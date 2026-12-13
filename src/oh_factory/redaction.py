"""Presentation redaction, including environments from earlier runner processes."""

import hashlib
import json
import re
from bisect import bisect_left
from collections import OrderedDict
from threading import Lock

from openhands.sdk.utils.redact import is_secret_key, redact_text_secrets, redact_url_credentials_in_text


_USAGE_FIELDS = frozenset({"prompt_tokens", "completion_tokens", "cache_read_tokens",
                           "cache_write_tokens", "reasoning_tokens"})
MAX_TEXT = 8192
MAX_OUTPUT_TEXT = 32768
MAX_RESPONSE_TEXT = 262144
MAX_FINGERPRINT_WINDOWS = 262144
OMITTED = '[Content omitted: dashboard redaction limit]'
JSON_OMITTED = '[Content omitted: invalid or excessively nested JSON]'
STORED_TEXT_LIMIT = '[Content omitted: stored text exceeds the 8 KiB limit]'
STORED_OUTPUT_LIMIT = '[Content omitted: stored stage output exceeds the 32 KiB limit]'
STORED_DELIVERY_LIMIT = '[Content omitted: stored delivery exceeds the 1 MiB limit]'
STORED_TEXT_UNAVAILABLE = '[Content omitted: stored text cannot be read safely]'
STORED_OMISSIONS = (STORED_TEXT_LIMIT, STORED_OUTPUT_LIMIT, STORED_DELIVERY_LIMIT,
                   STORED_TEXT_UNAVAILABLE, OMITTED)
OMISSION_MARKERS = (JSON_OMITTED, *STORED_OMISSIONS)


def check_json_depth(value, depth=0):
    if isinstance(value, (dict, list)):
        if depth >= 32:
            raise RecursionError
        for child in value.values() if isinstance(value, dict) else value:
            check_json_depth(child, depth + 1)


JSON_STRING = re.compile(r'"(?:\\.|[^"\\])*"')
JSON_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|.)')
JSON_KEY = re.compile(r'\s*:')
JSON_OPENER = re.compile(r'[\[{]')
JSON_TOKEN = re.compile(f'{JSON_STRING.pattern}|{JSON_OPENER.pattern}')


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return result


JSON_DECODER = json.JSONDecoder(object_pairs_hook=unique_object)


def json_fragments(value):
    end = 0
    for match in JSON_OPENER.finditer(value):
        start = match.start()
        if start < end:
            continue
        try:
            parsed, end = JSON_DECODER.raw_decode(value, start)
        except json.JSONDecodeError:
            continue
        check_json_depth(parsed)
        yield start, end, parsed


def quoted_spans(value):
    # A log prefix can escape an opening quote; try every opener at each real close.
    starts = []
    escaped = False
    for index, char in enumerate(value):
        if char == '"':
            if not escaped:
                for start in starts:
                    yield start, index + 1
                starts = []
            starts.append(index)
        escaped = char == '\\' and not escaped


def masked_spans(value, spans):
    pieces = []
    cursor = 0
    for start, end in spans:
        pieces.extend((value[cursor:start], '[REDACTED]'))
        cursor = end
    return ''.join(pieces) + value[cursor:]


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
            check_json_depth(parsed)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, (dict, list)):
            # Match decoded credentials regardless of whitespace or object key order.
            values.add(json.dumps(parsed, sort_keys=True, separators=(',', ':')))
    values |= {json.dumps(v)[1:-1] for v in values}
    return {(len(v), hashlib.sha256(v.encode()).hexdigest()) for v in values}


class Redactor:
    def __init__(self, hashes=(), environments=(), *, cache=None, max_text=MAX_TEXT):
        self.hashes = {}
        self.policy = frozenset(set(hashes) | fingerprints(environments))
        for length, digest in self.policy:
            self.hashes.setdefault(length, set()).add(digest)
        self.cache = cache if cache is not None else RedactionCache()
        self.cache.activate(self.policy)
        self.remaining_text = MAX_RESPONSE_TEXT
        self.max_text = max_text
        self.remaining_windows = MAX_FINGERPRINT_WINDOWS
        self.omissions = 0

    def _string(self, value, mode, sanitize):
        # Omit whole values: cutting raw text could split a credential or its header.
        if len(value) > min(self.max_text, self.remaining_text):
            self.omissions += 1
            return OMITTED
        self.remaining_text -= len(value)
        try:
            digest = hashlib.sha256(value.encode()).hexdigest()
        except UnicodeError:
            self.omissions += 1
            return JSON_OMITTED
        key = (self.policy, mode, len(value), digest)
        cached = self.cache.get(key) if len(value) >= 128 else None
        if cached is not None:
            return cached
        omissions = self.omissions
        try:
            result = sanitize(value)
        except (RecursionError, ValueError):
            self.omissions += 1
            return JSON_OMITTED
        if len(value) >= 128 and self.omissions == omissions:
            self.cache.put(key, result)
        return result

    def _mask_fingerprints(self, value):
        work = sum(max(0, len(value) - length + 1) for length in self.hashes)
        if work > self.remaining_windows:
            self.omissions += 1
            return None
        self.remaining_windows -= work
        spans = []
        # Match canonical objects before a raw match can change one of their members.
        def match_object(parsed, start, end):
            encoded = json.dumps(parsed, sort_keys=True, separators=(',', ':'))
            if hashlib.sha256(encoded.encode()).hexdigest() in self.hashes.get(len(encoded), ()):
                spans.append((start, end))

        if self.hashes:
            structured = []
            for start, end, parsed in json_fragments(value):
                structured.append((start, end))
                match_object(parsed, start, end)
                # Decode quoted strings separately so an invalid nested field stays local.
                for token in JSON_TOKEN.finditer(value, start + 1, end):
                    if token[0] in ('{', '['):
                        child, stop = JSON_DECODER.raw_decode(value, token.start())
                        match_object(child, token.start(), stop)
            structure_index = 0
            structure_starts = [start for start, _ in structured]
            masked_until = 0
            for start, end in quoted_spans(value):
                if end <= masked_until:
                    continue
                while structure_index < len(structured) and structured[structure_index][1] <= start:
                    structure_index += 1
                if structure_index < len(structured) and structured[structure_index][0] < end:
                    # Parsed structures identify string boundaries; avoid rescanning enclosed fragments.
                    last = bisect_left(structure_starts, end) - 1
                    if structured[structure_index][0] <= start or structured[last][1] >= end:
                        continue
                # Fully enclosed fragments may belong to an escaped enclosing credential.
                if end - start > self.remaining_windows:
                    self.omissions += 1
                    return None
                self.remaining_windows -= end - start
                try:
                    decoded = JSON_DECODER.decode(value[start:end])
                except ValueError:
                    continue
                omissions = self.omissions
                cleaned = self.text(decoded)
                if self.omissions != omissions:
                    return None
                if cleaned != decoded:
                    spans.append((start, end))
                    masked_until = end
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
        return merged

    def _mask_json_spans(self, value, spans, *, redact_keys=True):
        # Defer a match inside a JSON string only if it is still a registered
        # fingerprint after decoding. Rewriting its raw bytes could break embedded JSON.
        pieces = []
        cursor = 0
        strings = JSON_STRING.finditer(value)
        string = next(strings, None)
        escape_cuts = None
        for start, end in spans:
            if start < cursor:
                if end <= cursor:
                    continue
                raise ValueError
            while string and string.end() <= start:
                string = next(strings, None)
                escape_cuts = None
            if string and string.start() < start and end < string.end():
                if escape_cuts is None:
                    escape_cuts = {i for escape in JSON_ESCAPE.finditer(value, string.start() + 1,
                                                                        string.end() - 1)
                                   for i in range(escape.start() + 1, escape.end())}
                key = JSON_KEY.match(value, string.end())
                if start not in escape_cuts and end not in escape_cuts:
                    decoded = json.loads('"' + value[start:end] + '"')
                    if (not key or redact_keys) and (
                            hashlib.sha256(decoded.encode()).hexdigest() in self.hashes.get(len(decoded), ())):
                        continue
                if key:
                    raise ValueError
                start, end = string.span()
                if start < cursor:
                    raise ValueError
            if string and string.start() == start and JSON_KEY.match(value, string.end()):
                raise ValueError
            pieces.extend((value[cursor:start], '"[REDACTED]"'))
            cursor = end
        return ''.join(pieces) + value[cursor:]

    def text(self, value):
        return self._string(value, 'text', self._text)

    def _text(self, value):
        if hashlib.sha256(value.encode()).hexdigest() in self.hashes.get(len(value), ()):
            return '[REDACTED]'
        # Locate matches in the original text, before rewriting any JSON.
        spans = self._mask_fingerprints(value)
        if spans is None:
            return OMITTED
        starts = [start for start, _ in spans]
        end = first = 0
        fragments = []
        for start, stop, parsed in json_fragments(value):
            left = bisect_left(starts, start, first)
            if left > first and spans[left - 1][1] > start:
                if spans[left - 1][1] >= stop:
                    continue
                self.omissions += 1
                return OMITTED
            right = bisect_left(starts, stop, left)
            if right > left and spans[right - 1][1] > stop:
                # A match crosses this JSON boundary. Keep the whole affected region masked.
                self.omissions += 1
                return OMITTED
            fragments.append(masked_spans(value[end:start],
                                          ((a - end, b - end) for a, b in spans[first:left])))
            fragment = value[start:stop]
            if left != right:
                try:
                    fragment = self._mask_json_spans(
                        fragment, ((a - start, b - start) for a, b in spans[left:right]))
                    parsed = JSON_DECODER.decode(fragment)
                except ValueError:
                    self.omissions += 1
                    return JSON_OMITTED
            cleaned = self.clean(parsed)
            if not value[:start].strip() and not value[stop:].strip():
                if cleaned == '[REDACTED]':
                    return cleaned
                return json.dumps(cleaned) if cleaned != parsed else value[:start] + fragment + value[stop:]
            fragments.append(json.dumps(cleaned) if cleaned != parsed else fragment)
            end, first = stop, right
        fragments.append(masked_spans(value[end:], ((a - end, b - end) for a, b in spans[first:])))
        value = ''.join(fragments)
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
            return value if value in OMISSION_MARKERS else self._string(value, 'clean', self._text)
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
                    k == "tokens" and (v in (None, *OMISSION_MARKERS) or isinstance(v, dict) and all(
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

    def json_record(self, value):
        """Decode an object field after checking fingerprints against its persisted form."""
        if value in (None, '[REDACTED]', *OMISSION_MARKERS):
            return value
        if not isinstance(value, str):
            return JSON_OMITTED
        try:
            original = JSON_DECODER.decode(value)
            check_json_depth(original)
            if original is not None and not isinstance(original, dict):
                return JSON_OMITTED
            masked = self._mask_fingerprints(value)
            if masked is None:
                return OMITTED
            result = JSON_DECODER.decode(self._mask_json_spans(value, masked, redact_keys=False))
            if result is None or result == '[REDACTED]' or isinstance(result, dict):
                return result
        except (ValueError, RecursionError):
            pass
        return JSON_OMITTED


def outbound_redactor(hashes, *, max_text=200_000):
    redactor = Redactor(hashes, max_text=max_text)
    redactor.remaining_text = 2_000_000
    redactor.remaining_windows = 8_000_000
    return redactor
