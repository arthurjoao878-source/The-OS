# THE HANDS

**Governed local execution for Windows**

The Hands is the execution layer of the LYRA / PHOENIX ecosystem. Its purpose is to translate authorized requests into bounded local actions, verify observable effects, and produce evidence of what actually happened.

**Python · C++17 · Win32 · CMake**

> **Development status:** Experimental. Not a production-ready security boundary. PHOENIX can order two kinds of action, opening a listed program and asking one exact window to close, and only in governed mode. Native service deployment remains on hold.

## One ecosystem, three distinct responsibilities

| Project | Responsibility |
| --- | --- |
| [LYRA](https://github.com/arthurjoao878-source/LYRA-L) | Intelligence, reasoning, context and planning |
| [PHOENIX](https://github.com/arthurjoao878-source/Phoenix-OS) | Authority, policy and orchestration |
| **THE HANDS** | Local execution, observation, verification and evidence |

```text
LYRA      -> proposes
PHOENIX   -> governs
THE HANDS -> executes and reports evidence
```

**Intelligence is not authority. Authority is not execution.**

The target architecture separates these responsibilities. The legacy local approval bridge remains migration debt, not a substitute for the future PHOENIX authority boundary.

## What The Hands does

- Provides explicit, bounded Windows action primitives through registered adapters.
- Supports local application and window interaction, keyboard and mouse operations, and controlled filesystem actions.
- Applies action-specific validation and confirmation requirements in the legacy execution path.
- Distinguishes an action being dispatched from its observable result being verified.
- Produces execution evidence instead of treating a model's assertion as proof of success.

The project is designed around allowlisted capabilities rather than unrestricted model-controlled shell execution.

## Governed mode

Governed mode leaves every registered action of The Hands to PHOENIX. It is off by default, and a person turns it on in the window. While it is on, The Hands refuses all 62 registered actions, including the read-only ones. It closes the doors of the product and is not a sandbox: the same Windows user can still turn it off or open programs by hand.

[PHOENIX OS 0.40.0](https://github.com/arthurjoao878-source/Phoenix-OS/releases/tag/v0.40.0) can then start `src/governed_executor.py` and order it to open one program from a fixed list, after a person approves that launch. The executor checks the program file, opens only that program and reports what happened. It needs Windows, Python 3.14 and only the standard library.

PHOENIX OS 0.41.0 can also order it to ask one exact window of a listed program to close, after a person approves that window. The request works like a click on the X. The Hands ends no process and answers no question of the program.

See the [governed mode guide](docs/protocols/PHOENIX_GOVERNED_MODE.md), in Portuguese, for the setup and the limits.

## Native execution roadmap

The independent The Hands development line is working toward a native Windows mediator with a narrowly scoped service identity, fail-closed checks and independent observation.

| Component | Current development status |
| --- | --- |
| Windows service and startup watchdog | Compiled experimental candidate |
| Dedicated identity checks | Implemented; positive service identity not yet qualified |
| SCM observer | Limited inventory validation completed |
| Process correlation by handle | Implemented and compiled; live validation pending |
| Deployment provenance checks | Limited negative-case validation completed |
| Native storage isolation | Not yet proven |
| Live PHOENIX authorization of the native mediator | Not connected |
| Operational deployment | **HOLD** |

These statuses describe the independent local development line. Its latest native checkpoint is not yet published to this repository's default branch. Compilation and experimental checks do not establish production security.

## Repository status

This repository originated as The OS and historically contained both LYRA and The Hands code. Development responsibilities are now separated; LYRA has its own repository.

Legacy names such as the `theos` Python package, configuration prefixes and historical documentation remain for compatibility. They are not an indication that the two components should be developed as one system.

- [Architecture reference](ARCHITECTURE.md)
- [Source code](src/)
- [Tests](tests/)
- [Technical documentation](docs/)
- [Historical README revisions](https://github.com/arthurjoao878-source/The-OS/commits/main/README.md)

The architecture and older documentation may describe transitional or historical behavior.

## Development and verification

For the historical Python implementation, use the dependencies declared in [pyproject.toml](pyproject.toml) and an isolated Python environment on Windows.

With development dependencies installed:

```powershell
python -m pytest -q
python -m ruff check .
```

Do not treat the presence of native source code or a successful build as authorization to install or start a Windows service. Deployment requires a separately approved environment and security qualification.

## Security principles

- Least privilege and explicit authority boundaries.
- Deny by default at an unconnected authority boundary.
- Bounded requests and target-specific validation.
- Independent verification wherever possible.
- Traceable evidence and honest reporting of uncertainty.
- No implied permission from model-generated proposals.

**LYRA thinks. PHOENIX governs. THE HANDS acts.**
