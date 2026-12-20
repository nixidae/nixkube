{#- One page per module: what it is for, its submodules, then each kind of
    member as a section with a summary table over the full entries. -#}
{{ fullname | escape | underline }}

.. automodule:: {{ fullname }}

{% if modules %}
Modules
-------

.. autosummary::
   :toctree:
   :recursive:
{% for item in modules %}
   {{ item }}
{%- endfor %}
{% endif %}

{%- for title, items, directive in [
  ("Classes", classes, "autoclass"),
  ("Exceptions", exceptions, "autoexception"),
  ("Functions", functions, "autofunction"),
  ("Data", attributes, "autodata"),
] %}
{%- if items %}

{{ title }}
{{ "-" * title | length }}

.. autosummary::
   :nosignatures:
{% for item in items %}
   {{ item }}
{%- endfor %}
{% for item in items %}

.. {{ directive }}:: {{ item }}
{%- if directive in ("autoclass", "autoexception") %}
   :members:
   :show-inheritance:
{%- endif %}
{%- endfor %}
{%- endif %}
{%- endfor %}
