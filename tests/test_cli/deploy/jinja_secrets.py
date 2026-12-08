from io import StringIO

from pyinfra.operations import files

files.template(
    src=StringIO("{{ password }}"),
    dest="/jinja-secret-keyword",
    jinja_globals={"password": "jinja-keyword-password"},
)

# Registrations may also be supplied positionally.
files.template(
    StringIO("{{ password }}"),
    "/jinja-secret-positional",
    None,
    None,
    None,
    True,
    None,
    None,
    {"password": "jinja-positional-password"},
)
