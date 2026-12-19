Docker runs now leave conflicting volumes and same-name container replacements
alone. Agent runners refuse to start on a replaced workspace, and `resume`
refuses to attach while a previous runner is still present.
