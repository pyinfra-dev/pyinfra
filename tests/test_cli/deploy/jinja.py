from pyinfra import config, host
from pyinfra.operations import files

files.template(
    src="jinja.j2",
    dest="/jinja-configured",
)

# In-place changes must affect neither earlier operations nor other hosts.
config.JINJA_GLOBALS["application"] = host.name
config.JINJA_FILTERS["shout"] = str.lower
config.JINJA_TESTS["positive"] = lambda value: value > 1
config.JINJA_ENV_KWARGS["keep_trailing_newline"] = True
files.template(
    src="jinja.j2",
    dest="/jinja-local",
)

files.template(
    src="jinja.j2",
    dest="/jinja-overridden",
    jinja_env_kwargs={"keep_trailing_newline": True},
    jinja_filters={"shout": str.lower},
    jinja_globals={"application": "OVERRIDE", "count": 0},
    jinja_tests={"positive": lambda value: value >= 0},
)

files.template(
    src="jinja.j2",
    dest="/jinja-render-data",
    application="render",
    count=0,
)
