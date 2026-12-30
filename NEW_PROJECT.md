# Start a new project with buildctl

Use the first run to write the project's foundation documents. Once those documents exist and you have reviewed them, make them required reading for future runs.

## 1. Create a Git baseline

This example assumes the new workspace is a sibling of `buildctl` named `my-project`. From the `buildctl` directory, create it and give Git a starting commit.

```sh
mkdir ../my-project
git -C ../my-project init
git -C ../my-project commit --allow-empty -m "Initialize project"
```

For an existing workspace, buildctl defaults to an isolated checkout of its current commit. Use `--in-place` to edit the source checkout directly. In-place implementation requires a clean working tree and index.

## 2. Give the agents a starting point

Create `skills/my-project/SKILL.md` in the `buildctl` repository. Keep the first version short. Describe the project's purpose, intended users, known constraints, and any decisions already made. For example:

```markdown
# My project

Build a local CLI that imports a CSV file and prints a validation summary.
Use Python 3.11 or newer. Record unresolved design decisions in `structure.md`.
```

Create `projects/my-project.toml` in the `buildctl` repository. The example check confirms that the three foundation documents exist after the build.

```toml
skill = "../skills/my-project/SKILL.md"

[[checks]]
name = "foundation-docs"
argv = ["python3", "-c", "from pathlib import Path; assert all(Path(name).is_file() and Path(name).read_text().strip() for name in ('README.md', 'AGENTS.md', 'structure.md'))"]
```

Add any existing specifications or examples to the manifest's `references` if the agents need them. Leave `required_reading` unset for this first run. `buildctl` checks those paths before the builder starts.

## 3. Run the foundation pass

From the `buildctl` directory, start a run. The CLI infers `projects/my-project.toml` from the workspace name.

```sh
.venv/bin/buildctl run --workspace ../my-project --read-only-check
```

At the goal prompt, describe the project and its intended audience, then give the agent this task:

> Create `README.md`, `AGENTS.md`, and `structure.md`. Use `README.md` to explain the project's purpose, audience, and initial scope. Use `AGENTS.md` to capture contributor guidance and checks we can run today. Use `structure.md` to describe the proposed layout, record design decisions and open questions, and identify the first implementation milestone. Keep the changes limited to these three files.

The research agent inventories the workspace and available references. The planner defines what the documents should cover. The builder writes them in the project checkout, verification runs the presence check, and the reviewer compares the documents with the goal. If something needs revision, enter feedback at the follow-up prompt to continue the same run.

## 4. Prepare the next run

Review and commit the foundation documents in the new project. Then add the files you want future agents to consult to `projects/my-project.toml`, above the first `[[checks]]` block.

```toml
required_reading = ["README.md", "AGENTS.md", "structure.md"]
```

Start the next run with the first implementation milestone from `structure.md`. Keep the presence check if it still serves a purpose, and add checks for the project's actual behavior as it develops.
