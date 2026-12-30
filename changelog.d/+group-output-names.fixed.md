Keep `step.output` available when a script, agent, `set` or sub-workflow step
returns both an `outputs` and an `errors` field. The step was read as a parallel
group, so `{{ step.output.outputs }}` failed in templates, routes and `for_each`
sources. Step names must also be unique across agents, parallel groups, and
`for_each` groups.
