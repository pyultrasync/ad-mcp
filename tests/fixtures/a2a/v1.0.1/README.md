# A2A specification samples, v1.0.1

Wire samples copied verbatim from the Agent2Agent (A2A) protocol specification, release
`v1.0.1` (the latest release on 2026-11-15), commit
`3303592588e388e62e0f69f701af531d2f4e3991`, file `docs/specification.md`:
https://github.com/a2aproject/A2A/blob/3303592588e388e62e0f69f701af531d2f4e3991/docs/specification.md

## License and attribution

The A2A repository is licensed under the Apache License 2.0 (SPDX identifier
`Apache-2.0`, from its `LICENSE` file at that commit):
https://github.com/a2aproject/A2A/blob/3303592588e388e62e0f69f701af531d2f4e3991/LICENSE

The samples are the A2A project's work, copied here with attribution and without change.
They are public specification examples, not data from any employer, company or real
person; the names, hosts and identifiers in them are the specification's own examples.

## How they were captured

Each sample file holds the exact bytes of the source lines that `manifest.json` names
(`source_lines`, `source_url`), plus one trailing newline. Nothing is edited or
reformatted. The two `.template.txt` files are JSON-RPC envelopes that the specification
publishes with comment placeholders, so they do not parse as JSON; they keep the `.txt`
extension for that reason.

`manifest.json` lists every file, the error codes taken from the specification's error
tables (marked `"from error table"`, with no JSON invented for them), and the requested
samples the specification does not contain at this release.

## Normative sources

Also copied verbatim at the same commit, listed under `normative_sources` in
`manifest.json` with their sha256:

- `a2a.proto`: `specification/a2a.proto`, the normative data model.
- `adr-001-protojson-serialization.md`: `adrs/adr-001-protojson-serialization.md`, the
  decision that the JSON wire form is the ProtoJSON serialization of `a2a.proto`.
- `specification-excerpt-methods-and-errors.md`: `docs/specification.md` lines 551 to 564
  (section 3.3.2 error table), 1160 to 1201 (sections 5.3 method mapping and 5.4 error code
  mappings) and 2431 to 2503 (section 9.5 JSON-RPC error handling), joined in that order
  with nothing added.
- `specification-excerpt-capabilities-and-version.md`: `docs/specification.md` lines 569
  to 579 (section 3.3.4 capability validation) and 706 to 742 (section 3.6 versioning
  through 3.6.2: the `A2A-Version` rule, an empty value read as 0.3, and
  `VersionNotSupportedError`), joined in that order with nothing added.

A shape with no verbatim example in the specification (for example a task reply in the
failed or rejected state, a GetTask reply, or most JSON-RPC error objects) is to be
derived from `a2a.proto` via ProtoJSON per ADR-001, never written from memory.
