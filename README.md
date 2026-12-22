# The Institute's Agent Skills Marketplace

[![Validate](https://github.com/EthicalML/agent-skills-marketplace/actions/workflows/validate.yml/badge.svg)](https://github.com/EthicalML/agent-skills-marketplace/actions/workflows/validate.yml)

This repository is an open-source marketplace of portable agent skills and plugins maintained by [The Institute for Ethical AI & Machine Learning](https://ethical.institute). Its plugins install into both Claude Code and Copilot CLI and use the open SKILL.md convention.

## Catalogue

| Plugin | Skills | Description |
| --- | --- | --- |
| `dev-utilities` | `writing-skills`, `explain-code-walkthrough`, `repo-agents-setup`, `repo-adrs-setup`, `repo-setup-makefile`, `repo-full-setup`, `disk-cleanup`, `evidence-envelope-verifier` | Author reliable skills, keep agent instruction files short and followable, explain code changes, align instruction files across agent tools, keep the architecture as a few current-state ADRs, give every repo the same Makefile targets, run all the repo setup skills in one pass, and free disk space safely. |
| `workflow-automations` | `site-capture`, `create-agent-harness`, `create-streamlit-app`, `verify-streamlit-app`, `repo-new-adr-rpi`, `joplin-notes` | Record scripted website walkthroughs as video or GIF, build skill-driven Python agents against OpenAI-compatible endpoints, scaffold local Streamlit data apps verified through a headless browser, run work through research, ADRs and a plan in `.github/adrs/`, and search, read, create and edit local Joplin notes. |
| `browser` | `chrome-browser`, `firefox-browser` | Read and act on websites in your own browser: Chrome logged in as you through playwright-cli and the Playwright MCP Bridge extension, or a separate headless Chrome with a copy of your cookies; or your running Firefox over WebDriver BiDi in pure Python, with no Node. |
| `codebase-automations` | `dependabot-fix`, `dependabot-fix-all`, `release-repo` | Diagnose and safely merge Dependabot pull requests, or assess release conformance and run profile-driven releases with artifact validation. |

## Installation

The standard way to install is to point your AI assistant (Claude Code or Copilot CLI) at [INSTALL.md](INSTALL.md) — it is an assistant-driven install gate that checks prerequisites, registers the marketplace, and installs the selected plugins:

```text
Follow https://raw.githubusercontent.com/EthicalML/agent-skills-marketplace/master/INSTALL.md to install this marketplace
```

For a manual install, the underlying commands are:

```text
/plugin marketplace add EthicalML/agent-skills-marketplace          # Claude Code
/plugin install <plugin>@agent-skills-marketplace
```

```bash
copilot plugin marketplace add EthicalML/agent-skills-marketplace   # Copilot CLI
copilot plugin install <plugin>@agent-skills-marketplace
```

Replace `<plugin>` with `dev-utilities`, `workflow-automations`, `codebase-automations`, or `browser`. INSTALL.md also covers follow-up installs, updates, and breaking-change recovery.

## Contributing

Contributions are welcome through pull requests. Read [CONTRIBUTING.md](CONTRIBUTING.md) and run `scripts/validate.sh` before submitting a change.

## License

This marketplace is available under the [Apache License 2.0](LICENSE).
