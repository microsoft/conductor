**UTF-8 BOM frontmatter support for skills and plugin agents**: `SKILL.md`
manifests and plugin `*.agent.md` definitions saved with a leading UTF-8 BOM
now parse their YAML frontmatter instead of failing with a missing-frontmatter
error, matching instruction file loading.
