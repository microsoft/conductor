**Null values in route conditions**: a Jinja2 `when` condition whose value is
null, `0.0` or `-0.0` no longer matches. `when: "{{ output.blocker }}"` with a null
`blocker` previously took the route, because the rendered text `None` counted
as true.
