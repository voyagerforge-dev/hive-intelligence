# Request recipes

A request recipe is data that says how to build the text of an API request. Hive App turns a recipe,
an environment and a few values into the exact method, URL, headers and body, and lists what to check
before sending. A person pastes the text into an API client such as Postman and sends it there.

Hive builds text only. It sends no request, opens no connection to the target system, and stores no
secret. Package `hive.recipes`, installed with `pip install "vf-hive[app]"`.

[`examples/requests/`](../../examples/requests/) is a complete folder for a made-up warehouse API.

## Where recipes live

Each project keeps its folder in its client folder: `clients/<project>/requests/`. The members of
the project are the only people who can build from it. Set `HIVE_APP_CLIENTS_DIR` to the `clients/`
folder, as [Configuration](configuration.md#hive-app) describes.

A changed file is read again on the next call. No restart and no code change is needed.

| File | Holds |
|---|---|
| `environments.yaml` (required) | Stacks, environments, variables and headers |
| `recipes/*.yaml` (required) | One recipe each |
| `requests.yaml` | The name and folder of each request in the API client's collection |
| `checks.yaml` | Rules that stop or warn before a request is sent |
| `fragments.yaml` | Fields and steps that several recipes share |
| `values.yaml` | Tables that expressions read as `lookup` |
| `examples/*.yaml` | Payloads that the recipes must reproduce |

Check a folder before a server reads it:

```bash
hive recipes check clients/acme/requests
```

It builds every variant on every environment, requires one `requests.yaml` entry for each call, and
compares each example with its recipe.

## Connector tools

The tools appear on the [Hive App connector](hive-app.md) when `HIVE_APP_CLIENTS_DIR` is set.

| Tool | Returns |
|---|---|
| `list_request_recipes(client="")` | The recipes, variants and environments of your projects |
| `describe_request(client, recipe, variant, environment="")` | The values the variant takes, where each comes from, and its steps |
| `build_request(client, recipe, variant, environment, values, counters, settings, steps, variables, view)` | The requests in order, and the checks |

Each request carries its method, URL, headers, body text, the collection request to paste it into, a
production warning, and how well the recipe is proven. A `view` of `variables` keeps `{{names}}` for
the API client. A view of `values` fills them in. The token always stays a variable.

Checks have three kinds: `stop`, `check` and `note`. While any `stop` check holds, every body is
empty, so nobody sends half of a chain.

## Safeguards

- A file that stores a token, a private key or a login inside an address is refused. The error names
  the file and the key, never the value.
- A variable listed under `blank` must stay empty in the folder.
- A variable, header or query value whose name says it is a secret, such as `apiKey`, is written as a
  `{{variable}}` and never as text. `build_request` does not fill such a variable.
- A key the folder does not know is refused, so a misspelt safeguard is not dropped in silence.
- A stack with `production: true` takes no `samples` and no `data`, so a person types each value.
  The default environment may not be production.
- On production, each request that can change data carries the warning. A `POST` that ends in
  `/search` or `/query` carries a note, and a `GET` carries neither.
- A link that leaves the folder is refused.

## Environments

```yaml
default: {stack: sandbox, environment: QA}
blank: [token]                       # variables the API client holds
base: envurl                         # the host variable of component URLs
warnings: {change: ..., read: ...}   # optional production texts
variables:
  - {key: envurl, value: ""}
  - {key: receiving, value: "{{envurl}}/receiving"}
  - {key: token, value: "", type: secret}
headers:
  Authorization: "Bearer {{token}}"
stacks:
  - name: sandbox
    values: {envurl: "https://sandbox.example.invalid"}
    environments:
      - name: QA
        samples: {item: SAMPLE-WIDGET}   # default values for fields
        data: {locations: [A-01]}        # read by expressions as env.data
```

An environment is named `<stack>-<environment>`. `{stack}` and `{environment}` in a value take its
names. A variable whose value is `{{envurl}}/name` is the base of every path that starts `/name`.

## Recipes

```yaml
id: inbound-shipment
title: Inbound shipment
form:
  - {id: shipment_id, label: Shipment id, kind: text, required: true,
     new_id: {prefix: SHP, digits: 6}}
  - {id: quantity, label: Quantity, kind: number, required: true, default: 10}
variants:
  - {id: standard, title: Standard, values: {priority: NORMAL}}
steps:
  - id: create
    title: Create the shipment
    operation: {method: POST, path: /receiving/api/shipments}
    body:
      ShipmentId: ${shipment_id}
      Priority: ${priority}
    post_response_vars: {shipmentId: data.ShipmentId}
```

### Fields

`kind` is `text`, `number`, `date`, `select`, `boolean`, `list` or `table`. A field takes its value
from the first of these that it has, unless the person gives one:

| Key | Value |
|---|---|
| `sample`, `sample_for` | The environment's `samples` entry |
| `setting` | A setting the person gives for the environment, such as a test customer |
| `new_id` | The next id from a counter the person gives: `{prefix, digits}` |
| `now` | The time now plus this many minutes, in UTC |
| `ask` | None: the person gives it |
| `default`, `default_for` | The value itself, by variant for `default_for` |

`default_expr` computes a value from the others, and sees the value above as `default`. A `table`
has `columns` and optional starting `rows`. A column also takes `new_id_when` and `required_when`.
A variant can fix a value with `values`, and `only` or `except` on a field, step or attribute
names the variants it belongs to.

### Bodies

- `${name}` in text is replaced. Text that is only `${name}` keeps the type, and an empty value
  leaves the key out.
- `{$each: list, $as: row, $item: template}` repeats a template. `$index` names a counter and
  `$with` walks other lists beside it.
- `{$if: expression, $then: template, $else: template}` chooses one.
- `{{name}}` stays as written: it is a variable of the API client.

A step also takes `query`, `headers`, `optional: {label, default}`, `each` (one request per row),
`when`, `derived` values, and `attributes`: each `{name, value, target}` sets a key in the object at
the `target` path. `request` names one collection request when several share the call.
`post_response_vars` and `request_vars` say which variable a later request reads, and the checks tell
the person to set it.

## Expressions and checks

Expressions use Jinja syntax in its sandbox. They see the field values, `env`, `lookup` and
`settings`. Filters include `shifted(minutes)` for a date and time in another zone, and
`before(text)`. The test `matching(pattern)` is a regular expression search.

```yaml
rules:
  - id: quantity-above-zero
    step: create                     # or operation: POST /path, or neither
    level: stop                      # stop, check or note
    when: quantity <= 0
    text: The quantity must be above 0.
```

A rule with `step` or `operation` also sees `body`, `step` and `requests`. `recipe`, a list of ids,
limits it to those recipes, and `for: [{as: line, in: body.Lines}]` evaluates it once per item. Rules wait while a
value is missing, because a body with holes would be reported twice. `always: true` runs a rule
anyway.

## Examples and proof levels

An example is a payload that a recipe must reproduce. It names the `recipe`, `variant`, `step`,
`form` values, `payload`, a `title` and its `source`.

`match` is `exact` (the default), `subset`, `shape` (same keys and types) or `mapped` (named paths
only). `deviations` lists each place where the body is meant to differ, with the reason. `covers`
applies the same payload to other variants.

The examples set how well each body is proven:

| Level | Meaning |
|---|---|
| 4 | A real payload proves the body |
| 3 | A real payload proves it, except the fields the checks name |
| 2 | Each field names its row in a mapping (`sources` on the step) |
| 1 | Documentation shows it (`docs` on the step, or a `documented` example) |
| 0 | Not proven, or a field is flagged as a guess (`flags` on the step) |

A field that a person adds to a body with level 4 lowers it to 3.
