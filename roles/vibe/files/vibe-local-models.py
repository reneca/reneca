#!/usr/bin/env python3
"""Ensure the [[providers]]/[[models]] elements of a Vibe config.toml match a desired state.

Reads the desired state as JSON on stdin:
  {"providers": [{"name": ...}, ...], "models": [{"alias": ...}, ...],
   "settings": {"api_timeout": 1800.0, ...},
   "manage_providers": ["litellm", ...], "manage_models": ["litellm", ...]}

Providers are identified by "name", models by "alias". Managed elements missing
from the desired state are removed; desired elements are added or updated, keeping
any extra keys already present. Top-level "settings" are added or updated in the
preamble before the first table header, and are never removed. All other content
stays byte-for-byte identical.
Prints "changed" or "unchanged" on stdout; failures exit non-zero without writing.
"""

import json
import os
import re
import sys
import tempfile
import tomllib

HEADER_RE = re.compile(r'^\s*(\[\[?)([A-Za-z0-9_.-]+)\]\]?\s*(#.*)?$')
ARRAYS = ('providers', 'models')
IDENTITY_KEY = {'providers': 'name', 'models': 'alias'}


def fail(message):
    print(f'vibe-local-models: {message}', file=sys.stderr)
    sys.exit(1)


def toml_value(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, list):
        return '[' + ', '.join(toml_value(item) for item in value) + ']'
    fail(f'unsupported value type: {type(value).__name__}')


def serialize(array, element):
    lines = [f'[[{array}]]\n']
    lines.extend(f'{key} = {toml_value(value)}\n' for key, value in element.items())
    return lines


def element_of(block, array):
    parsed = tomllib.loads(''.join(block))
    elements = parsed.get(array)
    if not isinstance(elements, list) or len(elements) != 1:
        fail(f'cannot parse a [[{array}]] block')
    return elements[0]


def main():
    if len(sys.argv) != 2:
        fail('usage: vibe-local-models.py CONFIG_PATH < desired-state.json')
    path = sys.argv[1]
    try:
        spec = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        fail(f'invalid desired state JSON: {error}')
    for array in ARRAYS:
        for element in spec.get(array, []):
            if IDENTITY_KEY[array] not in element:
                fail(f'desired {array} element without "{IDENTITY_KEY[array]}"')
    desired = {
        array: {element[IDENTITY_KEY[array]]: element for element in spec.get(array, [])}
        for array in ARRAYS
    }
    managed = {array: set(spec.get(f'manage_{array}', [])) for array in ARRAYS}

    if os.path.exists(path):
        with open(path, 'rb') as handle:
            text = handle.read().decode('utf-8')
        try:
            current = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            fail(f'existing config is not valid TOML: {error}')
    else:
        text = ''
        current = {}

    lines = text.splitlines(keepends=True)
    # Blocks run from each header line to the line before the next header.
    starts = [i for i, line in enumerate(lines) if HEADER_RE.match(line.rstrip('\r\n'))]
    blocks = [
        (start, starts[index + 1] if index + 1 < len(starts) else len(lines))
        for index, start in enumerate(starts)
    ]

    edits = []  # (start, end, replacement lines); an empty replacement removes the block
    to_append = {array: [] for array in ARRAYS}
    for array in ARRAYS:
        key = IDENTITY_KEY[array]
        found = set()
        for start, end in blocks:
            match = HEADER_RE.match(lines[start].rstrip('\r\n'))
            if match.group(1) != '[[' or match.group(2) != array:
                continue
            element = element_of(lines[start:end], array)
            identity = element.get(key)
            if identity is None or identity in found:
                continue
            found.add(identity)
            if identity in managed[array] and identity not in desired[array]:
                edits.append((start, end, []))
            elif identity in desired[array]:
                want = desired[array][identity]
                if any(element.get(k) != v for k, v in want.items()):
                    merged = dict(element)
                    merged.update(want)
                    trailing = []
                    for line in reversed(lines[start:end]):
                        if line.strip():
                            break
                        trailing.insert(0, line)
                    edits.append((start, end, serialize(array, merged) + trailing))
        to_append[array] = [
            want for identity, want in desired[array].items() if identity not in found
        ]

    # Top-level settings live in the preamble, before the first table header.
    settings = spec.get('settings', {})
    preamble_end = starts[0] if starts else len(lines)
    insert_at = preamble_end
    while insert_at > 0 and not lines[insert_at - 1].strip():
        insert_at -= 1
    settings_insert = []
    for key, value in settings.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', key):
            fail(f'invalid setting name: {key!r}')
        if key in current and current[key] == value:
            continue
        line = f'{key} = {toml_value(value)}\n'
        for index in range(preamble_end):
            if re.match(rf'\s*{re.escape(key)}\s*=', lines[index]):
                edits.append((index, index + 1, [line]))
                break
        else:
            settings_insert.append(line)

    new_lines = list(lines)
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0], reverse=True):
        new_lines[start:end] = replacement
    # Settings replacements are single lines before insert_at and block edits start
    # at or after it, so the insertion point is still valid after the edit pass.
    if settings_insert:
        new_lines[insert_at:insert_at] = settings_insert
    appended = []
    for array in ARRAYS:
        for want in to_append[array]:
            if appended:
                appended.append('\n')
            appended.extend(serialize(array, want))
    if appended:
        if new_lines and new_lines[-1].strip():
            new_lines.append('\n')
        new_lines.extend(appended)
    new_text = ''.join(new_lines)

    if new_text == text:
        print('unchanged')
        return
    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as error:
        fail(f'refusing to write invalid TOML: {error}')

    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(new_text.encode('utf-8'))
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
    print('changed')


if __name__ == '__main__':
    main()
