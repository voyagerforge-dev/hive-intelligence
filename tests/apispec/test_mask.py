"""The text rules: what is masked inside text, and what stays. Every value here is invented."""
import base64

import pytest

from hive.apispec import mask as m

# Invented secrets. None has the format of a real key unless a test builds one.
PW = "Wq7#vTn4pLz"
WORD = "marmalade"
RANDOM = "q7ZxVj2KwPm9LrNtBc4YhGf8DsA1"
JWT = ".".join(["eyJ" + "F4ke0nly" * 2, "F4ke0nly" * 2, "F4ke0nly" * 2])
AWS = "AKIA" + "F4KE0NLY" * 2
BASIC = base64.b64encode(f"robot:{PW}".encode()).decode()


def masked(text, rules=m.TEXT, near=""):
    return m.apply(text, m.find(text, rules, near))


def detectors(text, rules=m.TEXT, near=""):
    return [(s.label, s.detector) for s in m.find(text, rules, near)]


@pytest.mark.parametrize(("text", "expected"), [
    # one-word and multi-word labels, as `Label: value`
    (f"Password: {PW}", "Password: [masked]"),
    (f"password: {WORD}", "password: [masked]"),
    ("Password: 483920", "Password: [masked]"),
    (f"Admin password: {PW}", "Admin password: [masked]"),
    (f"Password for the SFTP user: {WORD}", "Password for the SFTP user: [masked]"),
    (f"Password (PROD): {WORD}", "Password (PROD): [masked]"),
    (f"DB Password = {WORD}", "DB Password = [masked]"),
    (f"**Password:** {WORD}", "**Password:** [masked]"),
    (f"Password:\t{WORD}", "Password:\t[masked]"),
    # a label marks its value, also one that looks like a question
    ("Password: Sunshine?", "Password: [masked]"),
    (f"Password - {PW}", "Password - [masked]"),
    (f"db_password={WORD}", "db_password=[masked]"),
    (f"adminPassword: {WORD}", "adminPassword: [masked]"),
    (f"SMTP_PASS={WORD}", "SMTP_PASS=[masked]"),
    (f"Pwd: {WORD}", "Pwd: [masked]"),
    ("Passphrase: 'correct horse battery'", "Passphrase: '[masked]'"),
    (f'"password": "{WORD}",', '"password": "[masked]",'),
    (f"Client Secret: {RANDOM}", "Client Secret: [masked]"),
    (f"API Key: {RANDOM}", "API Key: [masked]"),
    (f"Access token: k3y-{WORD}-77", "Access token: [masked]"),
    (f"Password: {PW} (expires monthly)", "Password: [masked] (expires monthly)"),
    (f"Password: {PW} for all users", "Password: [masked] for all users"),
    (f"User: robot, Password: {WORD}", "User: robot, Password: [masked]"),
    (f"Password:\n{PW}", "Password:\n[masked]"),
    (f"<Password>{WORD}</Password>", "<Password>[masked]</Password>"),
    (f"<doc>The password is {PW}.</doc>", "<doc>The password is [masked].</doc>"),
    (f"<p>Password: {WORD}</p>", "<p>Password: [masked]</p>"),
    # a call that sets a labelled name, and an element that pairs one with its value
    (f'pm.environment.set("password", "{PW}");', 'pm.environment.set("password", "[masked]");'),
    (f"pm.collectionVariables.set('client_secret', '{RANDOM}')",
     "pm.collectionVariables.set('client_secret', '[masked]')"),
    (f'postman.setEnvironmentVariable("db.password", "{WORD}");',
     'postman.setEnvironmentVariable("db.password", "[masked]");'),
    (f'<add key="password" value="{PW}" />', '<add key="password" value="[masked]" />'),
    (f"<property name='ClientSecret' value='{RANDOM}'/>",
     "<property name='ClientSecret' value='[masked]'/>"),
    (f'<add value="{PW}>x" key="Admin Password"/>', '<add value="[masked]" key="Admin Password"/>'),
    (f"<ns:ClientSecret type='x'>{WORD}</ns:ClientSecret>",
     "<ns:ClientSecret type='x'>[masked]</ns:ClientSecret>"),
    # a bare $NAME is a value: only ${NAME} and <name> refer to one
    ("Password: $DB_PASSWORD", "Password: [masked]"),
    ("password=$secretValue", "password=[masked]"),
    ("Authorization: Bearer $TOKEN", "Authorization: Bearer [masked]"),
    # login notes
    (f"Login: robot / {PW}", "Login: robot / [masked]"),
    (f"Credentials: robot/{WORD}", "Credentials: robot/[masked]"),
    (f"User/Password: robot/{WORD}", "User/Password: robot/[masked]"),
    (f"Username / Password - robot / {WORD}", "Username / Password - robot / [masked]"),
    (f"log in with robot/{PW} first", "log in with robot/[masked] first"),
    (f"user: robot pass: {WORD}", "user: robot pass: [masked]"),
    (f"The admin password is {PW}.", "The admin password is [masked]."),
    (f"The password is '{WORD}'.", "The password is '[masked]'."),
    (f"Sign in as robot with password {PW}", "Sign in as robot with password [masked]"),
    (f"The password for robot was reset to {PW} today",
     "The password for robot was reset to [masked] today"),
    (f"Use {PW} as the password", "Use [masked] as the password"),
    (f"curl -u robot:{WORD} https://widgets.invalid/",
     "curl -u robot:[masked] https://widgets.invalid/"),
    # connection strings and URLs: the user and the host stay
    (f"postgres://robot:{WORD}@db.invalid:5432/app",
     "postgres://robot:[masked]@db.invalid:5432/app"),
    (f"ftp://robot:p@ss{WORD}@files.invalid/in", "ftp://robot:[masked]@files.invalid/in"),
    (f"redis://:{WORD}@cache.invalid", "redis://:[masked]@cache.invalid"),
    (f"jdbc:oracle:thin:robot/{WORD}@//db.invalid:1521/WM",
     "jdbc:oracle:thin:robot/[masked]@//db.invalid:1521/WM"),
    (f"sqlplus robot/{WORD}@db.invalid:1521/WM", "sqlplus robot/[masked]@db.invalid:1521/WM"),
    (f"Server=db.invalid;User Id=robot;Password={WORD};Timeout=30",
     "Server=db.invalid;User Id=robot;Password=[masked];Timeout=30"),
    (f"DefaultEndpointsProtocol=https;AccountName=widget;AccountKey={RANDOM}==;",
     "DefaultEndpointsProtocol=https;AccountName=widget;AccountKey=[masked];"),
    (f"https://widgets.invalid/in?client_id=w&client_secret={WORD}&page=2",
     "https://widgets.invalid/in?client_id=w&client_secret=[masked]&page=2"),
    (f"https://store.invalid/b?sv=2024&sig={RANDOM}", "https://store.invalid/b?sv=2024&sig=[masked]"),
    # auth headers and known formats, wherever they stand
    (f"Authorization: Basic {BASIC}", "Authorization: Basic [masked]"),
    (f"send Bearer {RANDOM} with it", "send Bearer [masked] with it"),
    (f"X-API-Key: {RANDOM}", "X-API-Key: [masked]"),
    (f"Cookie: session={RANDOM}", "Cookie: [masked]"),
    # the cookie header as a quoted field, such as a request that a log holds as JSON
    (f'  "cookie": "theme=dark; x_JSESSIONID={RANDOM}",', '  "cookie": "[masked]",'),
    (f"{{'Set-Cookie': 'session={RANDOM}'}}", "{'Set-Cookie': '[masked]'}"),
    (f"the key {AWS} signs it", "the key [masked] signs it"),
    (f"got {JWT} back", "got [masked] back"),
    # long random strings near a secret word
    (f"the token we use today, {RANDOM}, ends soon", "the token we use today, [masked], ends soon"),
    (f"{RANDOM} is the shared secret", "[masked] is the shared secret"),
    ("secret value 9f8e7d6c5b4a39281706f5e4d3c2b1a0 here",
     "secret value [masked] here"),
])
def test_a_secret_value_is_masked_and_its_label_stays(text, expected):
    assert masked(text) == expected


@pytest.mark.parametrize("text", [
    # A link whose title ends with the word.
    "- [Reset Password Policy](/policy-2024-v1)",
    "- [Password Encryption](/password-encryption$overview)",
    # A token of a screen or a permission is a word.
    "**First token:** `createorupdate`",
    "Last token: 'fulfillmentline'",
    # A value that the document already hides.
    '"childSecret": "9a**************a9"',
    '"sessionToken": "aaB***************************"',
    "The password is rotated every month.",
    "Password: ask the service desk.",
    "Password: Required",
    "Password: string",
    "Password: VARCHAR2(64)",
    "Password: ********",
    "Password: xxxxxxxx",
    "Password: N/A",
    "Password: The password of the integration user",
    "Password: [masked]",
    "Password: ${DB_PASSWORD}",
    "Password: <your password>",
    "password=<left out: possible credential>",
    "Password:",
    "Password policy: Strict2024",
    "Password reset URL: https://widgets.invalid/reset",
    "Token endpoint: https://widgets.invalid/oauth/token",
    "token_url=https://widgets.invalid/oauth/token",
    "Token expiry: 3600",
    "max_token: 4096",
    "Password field: userPassword",
    "Client secret: clientSecret",
    "The password field is required.",
    "The password is case-sensitive.",
    # a question about a password holds none
    "Do the testers need a password Reminder?",
    "Should the robot save the password Anyway??",
    "Is the password Expired?",
    "The password is AES256 encrypted.",
    "Passwords are hashed with SHA-256.",
    "Primary key: ORDER_ID",
    "Sort key: facility01",
    "Pass: all 12 steps",
    "Login: username/password",
    "Login with SSO/SAML",
    "Credentials: see the vault",
    "Server=db.invalid;User Id=robot;Timeout=30",
    "postgres://robot:${PW}@db.invalid/app",
    "postgres://robot:<password>@db.invalid/app",
    "https://widgets.invalid:8443/a@b",
    "User: robot",
    "Host: db.invalid",
    "Authorization: Bearer <token>",
    "Authorization: Basic auth",
    "The bearer token expires.",
    "token HST_XNT_ASN_GCPQ_OUTBOUND_V2 is the topic",
    "The token is sent to getOrderByIdForTenantVersion2Service",
    "secret /opt/widgets/config/Version2/application.properties",
    "the token 3f2b8c1a-9d4e-4f6a-8b2c-1e5d7a9c0b3f identifies the run",
    f"the checksum {RANDOM} of the file",
    "A key file starts with -----BEGIN PRIVATE KEY----- and is sent once.",
])
def test_a_design_fact_or_a_reference_stays(text):
    assert masked(text) == text


def test_each_mask_names_its_label_and_detector_and_never_the_value():
    text = (f"Admin password: {PW}\npostgres://robot:{WORD}@db.invalid\n{AWS}\n"
            f"X-API-Key: {RANDOM}\nLogin: robot / {PW}")
    found = detectors(text)
    assert ("password", m.LABELLED) in found
    assert ("URL user info", m.URL_CREDENTIAL) in found
    assert ("AWS access key id", m.KNOWN_FORMAT) in found
    assert ("X-API-Key", m.AUTH_HEADER) in found
    assert ("Login", m.LOGIN_NOTE) in found
    for label, _ in found:
        assert not any(v in label for v in (PW, WORD, AWS, RANDOM))


@pytest.mark.parametrize(("text", "labels"), [
    (f"Password: {WORD} Token: {RANDOM}", ["Password", "Token"]),
    (f"pwd: cat api key: {RANDOM}", ["pwd", "api key"]),
    (f"<{WORD}Password>{PW}</{WORD}Password>", ["Password"]),
])
def test_a_label_is_the_secret_word_and_none_of_the_words_around_it(text, labels):
    assert [label for label, _ in detectors(text)] == labels


def test_a_connection_string_value_is_named_as_one():
    assert detectors(f"Server=x;Password={WORD};") == [("Password", m.CONNECTION_STRING)]


def test_the_label_of_a_random_string_is_the_secret_word():
    assert detectors(f"our token today {RANDOM}") == [("token", m.NEAR_WORD)]


def test_a_secret_word_outside_the_text_counts_for_a_random_string():
    assert masked(RANDOM) == RANDOM
    assert masked(RANDOM, near="X-Auth-Token") == m.MASK


def test_masking_twice_changes_nothing_more():
    text = f"Password: {PW} and postgres://robot:{WORD}@db.invalid and {AWS}"
    assert masked(masked(text)) == masked(text)


# -- copies --------------------------------------------------------------------------------------

def test_a_copy_of_a_token_is_found_where_no_label_stands():
    copies = m.Copies(m.TEXT)
    copies.learn(RANDOM, "API Key")
    text = f"Then call it with {RANDOM}."
    assert m.apply(text, copies.find(text)) == "Then call it with [masked]."
    assert [(s.label, s.detector) for s in copies.find(text)] == [("API Key", m.COPY)]


def test_a_plain_word_is_not_looked_for_elsewhere():
    copies = m.Copies(m.TEXT)
    copies.learn(WORD, "Password")
    assert copies.find(f"The {WORD} is on the shelf.") == []


def test_a_copy_must_stand_alone():
    copies = m.Copies(m.TEXT)
    copies.learn("Widget2024", "Password")
    assert copies.find("Widget2024Extended, preWidget2024 and Widget2024-default") == []
    assert len(copies.find("(Widget2024) Widget2024!")) == 2


def test_a_documentation_placeholder_is_not_a_copy_in_an_api():
    copies = m.Copies(m.API_PROSE)
    copies.learn("Password@123", "password")
    copies.learn(RANDOM, "token")
    assert [s.label for s in copies.find(f"Password@123 {RANDOM}")] == ["token"]


# -- the stricter rules of API records -----------------------------------------------------------

@pytest.mark.parametrize("text", [
    "A password such as described-Password@123 works.",
    "Password: Password@123",
    "password: string",
    "Set password to Welcome1.",
    "password: marmalade",
    "Example login: admin / admin123",
    "The token is example-token-0001.",
    "Use client_secret=your-client-secret-here1",
    "postgres://user:password@host:5432/db",
    "Password reset time 2024-03-01T10:15:00Z",
])
def test_api_prose_keeps_documentation(text):
    assert masked(text, m.API_PROSE) == text


@pytest.mark.parametrize(("text", "expected"), [
    (f"Sandbox login: robot / {PW}", "Sandbox login: robot / [masked]"),
    (f"Password: {PW}", "Password: [masked]"),
    (f"the password is {PW}", "the password is [masked]"),
    (f"https://robot:{PW}@sandbox.invalid/v1", "https://robot:[masked]@sandbox.invalid/v1"),
    (f"our token {RANDOM}", "our token [masked]"),
])
def test_api_prose_masks_what_is_plainly_a_secret(text, expected):
    assert masked(text, m.API_PROSE) == expected


@pytest.mark.parametrize("text", [
    f"/fields?password={PW}",
    f'{{"client_secret": "{PW}"}}',
    f"<a><Password>{PW}</Password></a>",
    f"Password: {PW}",
    "{{host}}/oauth?access_token={{token}}",
])
def test_a_field_name_alone_removes_nothing_from_a_field_of_an_api(text):
    assert masked(text, m.API_FIELD) == text


@pytest.mark.parametrize(("text", "expected"), [
    (f"/in?access_token={RANDOM}", "/in?access_token=[masked]"),
    (f'{{"apiToken": "{RANDOM}"}}', '{"apiToken": "[masked]"}'),
    (f"https://robot:{PW}@sandbox.invalid/v1", "https://robot:[masked]@sandbox.invalid/v1"),
])
def test_a_field_of_an_api_loses_a_real_token(text, expected):
    assert masked(text, m.API_FIELD) == expected


@pytest.mark.parametrize("text", ["{{token}}", "token={access_token}", "Password: {{password}}"])
def test_a_template_of_an_api_is_a_reference(text):
    assert masked(text, m.API_PROSE) == text


# -- tables --------------------------------------------------------------------------------------

def cells(grid):
    return {(r, c): (s.label, s.detector)
            for (r, c), spans in m.grid(grid).items() for s in spans}


def test_each_value_under_a_secret_column_is_masked():
    grid = [["Environment", "User", "Password"], ["PROD", "robot", WORD], ["UAT", "robot", PW],
            ["DEV", "robot", "${DEV_PASSWORD}"], ["QA", "robot", ""]]
    assert cells(grid) == {(1, 2): ("Password", m.LABELLED), (2, 2): ("Password", m.LABELLED)}


@pytest.mark.parametrize(("grid", "expected"), [
    # a key/value table whose first row is the password: the keys below it are no passwords
    ([["Admin password", PW], ["Host", "db.invalid"], ["Port", "5432"], ["Database", "orders"]],
     {(0, 1)}),
    ([["Password", RANDOM], ["Server", "ftpserver01"], ["Folder", "inbound"]], {(0, 1)}),
    ([["Password", "${DB_PASSWORD}"], ["Server", "ftpserver01"]], set()),
    # nothing tells the shape: both readings hold, so that no password stays
    ([["Password", "Welcome"], ["Server", "inbound"]], {(0, 1), (1, 0)}),
    ([["Password", WORD], ["Server", "ftpserver01"]], {(0, 1), (1, 0)}),
    ([["password", "Account"], ["goldfinch", "robot"]], {(0, 1), (1, 0)}),
    # an ordinary column title beside the label is no value: the passwords below it go
    ([["Password (UAT)", "Environment 2"], ["kingfisher", "Portal"]], {(1, 0)}),
    ([["Passcode", "used by"], ["albatross", "portal"]], {(1, 0)}),
    ([["Password", "Owner's team"], ["wagtail", "Finance"]], {(1, 0)}),
    ([["Password", "Owner, team"], ["siskin", "Finance"]], {(1, 0)}),
    ([["Password", "username"], ["Linnet", "robot"]], {(1, 0)}),
    # also a title of one word that has a digit or a mark
    ([["Password", "Environment2"], ["Dunnock", "Portal"]], {(0, 1), (1, 0)}),
    ([["Password", "Account#"], ["Nightjar", "Portal"]], {(0, 1), (1, 0)}),
    # a password column of two: the other title names a column
    ([["Password", "Owner"], ["Vault entry 4", "Platform team"]], set()),
    ([["Password", "Owner"], [WORD, "robot"], [PW, "robot"]], {(1, 0), (2, 0)}),
    ([["User", "Password"], ["robot", WORD]], {(1, 1)}),
])
def test_a_table_of_two_columns_is_read_by_its_shape(grid, expected):
    assert set(cells(grid)) == expected


def test_a_value_beside_a_label_cell_is_masked():
    grid = [["Host", "db.invalid"], ["User", "robot"], ["Admin Password", WORD],
            ["Client Secret:", RANDOM]]
    assert cells(grid) == {(2, 1): ("Password", m.LABELLED),
                           (3, 1): ("Secret", m.LABELLED)}


@pytest.mark.parametrize("grid", [
    [["Field", "Type", "Description"], ["Password", "String", "The password of the user"]],
    [["Field", "Mapping"], ["Password", "UserPassword"], ["Token", "AuthToken"]],
    [["Attribute", "Value"], ["Password", "required"]],
    [["Name", "Token"], ["start", "BEGIN"], ["facility", "Facility01"]],
    [["Password Policy", "Value"], ["Minimum length", "12"]],
    [["Field Name", "Password", "Mandatory"], ["x", "VARCHAR2(64)", "Yes"]],
    # a part number that ends in `pw` after a digit is a code, not the label of a password
    [["Item", "Long Part No.", "Preferred Item"], ["COG4-1#00", "WX8-168TY2CL23K70PW", "COG168-1#00"]],
    [["Part", "WX8K70PW"], ["Preferred", "COG168-1#00"]],
])
def test_a_field_table_keeps_its_names_and_types(grid):
    assert cells(grid) == {}


@pytest.mark.parametrize("label", ["PW", "Admin PW", "db_pw", "Env2 PW", "UAT-pw"])
def test_a_short_password_label_still_marks_the_value_beside_it(label):
    assert set(cells([["Host", "db.invalid"], [label, PW]])) == {(1, 1)}
