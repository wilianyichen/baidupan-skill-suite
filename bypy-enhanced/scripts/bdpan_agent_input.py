"""Translate a strict, single JSON request into the same argument parser as the CLI."""
import argparse
import json
import re

LIMIT = 65536


class InvalidArguments(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        self.fields = {}
        super().__init__(*args, **kwargs)

    def error(self, message):
        raise InvalidArguments  # Never echo arbitrary CLI arguments.

    def add_argument(self, *names, **kwargs):
        action = super().add_argument(*names, **kwargs)
        if kwargs.get("action") == "help":
            return action
        # The schema and argv encoder share declarations with the human CLI.
        scalar = {"type": "integer" if action.type is int else "string"}
        if action.choices:
            scalar["enum"] = list(action.choices)
        if kwargs.get("action") == "store_true":
            schema = {"type": "boolean"}
        elif kwargs.get("action") == "append" or action.nargs == "+":
            schema = {"type": "array", "items": scalar, "minItems": 1}
        else:
            schema = scalar
        if action.help:
            schema["description"] = action.help
        if action.default is not None:
            schema["default"] = action.default
        self.fields[action.dest] = (action, schema)
        return action

    def input_schema(self):
        return {"type": "object", "additionalProperties": False,
                "properties": {key: spec for key, (_, spec) in self.fields.items()},
                "required": [key for key, (item, _) in self.fields.items() if item.required]}

    def encode(self, arguments):
        if type(arguments) is not dict or arguments.keys() - self.fields.keys():
            raise InvalidArguments
        options, positional = [], []
        for key, (item, spec) in self.fields.items():
            if key not in arguments:
                if item.required:
                    raise InvalidArguments
                continue
            value = arguments[key]
            if spec["type"] == "boolean":
                if type(value) is not bool:
                    raise InvalidArguments
                if value:
                    options.append(item.option_strings[0])
                continue
            if spec["type"] == "array":
                if type(value) is not list or not value:
                    raise InvalidArguments
                values, scalar = value, spec["items"]
            else:
                values, scalar = [value], spec
            for element in values:
                expected = int if scalar["type"] == "integer" else str
                if type(element) is not expected:
                    raise InvalidArguments
                text = str(element)
                if not text or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", text):
                    raise InvalidArguments
                if item.option_strings:
                    options.append(item.option_strings[0] + "=" + text)
                else:
                    positional.append(text)
        # The value of a path, keyword, or glob must never become an option.
        return options + (["--", *positional] if positional else [])


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidArguments
    return result


def decode(stream, schema, commands):
    """Exactly one bounded UTF-8 object followed by EOF. No fallback to shell parsing."""
    try:
        raw = stream.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise InvalidArguments
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
        if (type(obj) is not dict or set(obj) != {"schema", "operation", "arguments"}
                or obj["schema"] != schema or obj["operation"] not in commands):
            raise InvalidArguments
        name = obj["operation"]
        return [name, *commands[name].encode(obj["arguments"])]
    except (TypeError, ValueError, RecursionError):
        raise InvalidArguments from None
