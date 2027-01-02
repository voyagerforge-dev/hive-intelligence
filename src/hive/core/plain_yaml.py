"""YAML that people submit for review: nothing in it may mean more than it shows."""
from __future__ import annotations

import yaml
from yaml.tokens import AliasToken, AnchorToken, TagToken


class _Loader(yaml.SafeLoader):
    place = ""

    def construct_mapping(self, node, deep=False):
        # SafeLoader's default would silently choose the last of duplicate keys.
        mapping: dict[str, object] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise ValueError(f"Use unique text keys{self.place}.")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


# Dates stay the text that was written.
_Loader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def load(source: str, place: str = "") -> object:
    """The value of `source`; ValueError or yaml.YAMLError when it is not plain YAML.

    `place` completes the refusal of a repeated key, such as " in the card header".
    """
    # Aliases let a few lines expand into gigabytes once a reader walks them.
    if any(isinstance(token, (AliasToken, AnchorToken, TagToken)) for token in yaml.scan(source)):
        raise ValueError("Use plain YAML without aliases, anchors or explicit tags.")
    loader = _Loader(source)
    loader.place = place
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
