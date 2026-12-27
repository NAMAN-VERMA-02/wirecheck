# TypeScript and JavaScript front end design

Status: proposal for issue 4. Nothing in this document enables a rule yet.
The only code shipped with it is `src/wirecheck/tsresolve.py`, a pure
resolution helper that no check calls. That keeps the first step reviewable
and keeps wirecheck silent on TypeScript and JavaScript files until one rule
lands end to end with positive and near miss tests.

## Decision summary

1. Parser: tree sitter with the TypeScript, TSX and JavaScript grammars,
   shipped as an optional extra so the core install stays at zero runtime
   dependencies. When the extra is absent, TypeScript and JavaScript files
   are skipped with no finding. Silence beats a guess.
2. First rule: WC101 for a relative import whose target file does not exist,
   and for a named import that the target module does not export. It needs
   only imports, exports and resolution, which is the smallest honest slice.
3. Module identity is the repo relative path, not a dotted name. Paths are
   what specifiers, barrels and package maps already speak.
4. Unknown stays unknown. Dynamic imports, `require`, star reexports,
   ambient declarations, generated files and unresolved package maps all
   produce silence, never a finding.

## Why this parser

The TypeScript compiler API gives real types, but it needs Node at runtime,
a second process boundary, and version matching with the project under
check. That breaks the zero dependency and fast hook story for every Python
user who never touches TypeScript. A hand written scanner in the standard
library would keep zero dependencies, but template literals, JSX, regular
expression literals and comment forms make a scanner easy to fool, and a
fooled scanner means false errors on correct code. Tree sitter parses all
three dialects with one interface, tolerates broken code while an agent is
mid edit, and can stay optional. Types are not needed for the first rules.
If a later rule truly needs types, it can be a separate opt in backend
behind the same model rather than a reason to change the first step.

## How facts map onto the existing model

Checks consume the index and never the syntax tree, so the front end only
has to fill the same shapes `pyparse.py` fills today.

1. `Module.path` is the repo relative path. `Module.name` carries the same
   path for these files, since there is no dotted name to invent. A later
   `language` field with a default keeps old cache entries readable, and
   the cache schema version moves when the field lands.
2. `Module.is_package` means the file is a barrel named `index` with a
   supported suffix. `Module.is_test` follows the existing test patterns
   plus the common `test` and `spec` suffix forms.
3. Each exported function, class, interface, type alias, enum and constant
   becomes a `Symbol`. Only exported symbols matter for WC101, but local
   symbols are recorded too so wiring rules can see them later.
4. Each import binding becomes an `ImportRef`. The `module` field holds the
   resolved repo relative path when resolution succeeds and the raw
   specifier when it does not. The `name` field holds the imported name,
   `default` for a default import, and `None` for a namespace import. The
   `type_checking` flag covers `import type` and inline `type` specifiers.
5. Reexports need one new fact, since `export { x } from "./y"` is both an
   import and an export. The proposal is an `exports` map on `Module` from
   exported name to the source path and source name, with a marker for star
   reexports that makes lookups through that barrel unknown.
6. Function arity maps onto `ParamSpec`. Required parameters count toward
   `n_required`, optional parameters join `positional` without counting,
   and a rest parameter sets `vararg`. Overloads, destructured parameters
   and `this` parameters make the spec unknown rather than wrong.
7. Class members map onto `ClassInfo`. Methods, fields and accessors fill
   the same member sets. Index signatures, declaration merging and external
   base classes set `dynamic`, which already means silence.

## Module resolution

Resolution is where false errors would come from, so it is specified before
any rule uses it and the pure parts land first in `tsresolve.py`.

1. Relative specifiers resolve against the importing file. Extensionless
   specifiers try the source suffixes, then declaration suffixes, then a
   barrel `index` file with each suffix.
2. A specifier ending in `.js`, `.jsx`, `.mjs` or `.cjs` also tries the
   matching TypeScript source, since projects that emit those files write
   imports against the emitted name.
3. `tsconfig.json` and `jsconfig.json` contribute `baseUrl` and `paths`.
   The longest matching prefix wins, one star is supported, and `extends`
   chains are followed with a depth cap. A config that fails to parse makes
   bare specifiers unknown, not missing.
4. Bare specifiers resolve through the nearest `package.json`. The
   `exports` map is read with condition order `types`, `import`, `require`,
   `default`, with exact subpaths and one star pattern. The `main`,
   `module` and `types` fields are the fallback when `exports` is absent.
   Workspace packages resolve to their source entry when the workspace map
   names a local directory.
5. Anything that resolves into `node_modules`, a declaration file with no
   source, or a path outside the repo is external. External targets are
   never reported as missing and their exports are never judged.
6. Barrel reexports are followed with a hop cap and a cycle guard. A star
   reexport, a CommonJS `export =` form, or an ambient `declare module`
   block makes the export set unknown.

## Rule order

1. WC101 first, scoped to relative imports and named imports from resolved
   project files. The hint names the real exports of the target file, or
   the closest matching file when the target itself is missing.
2. WC103 next, for namespace imports where the member read is not exported.
3. WC302 and WC303 after that, treating a barrel `index` file the way
   `__init__.py` is treated today. A new module beside siblings that the
   barrel reexports must itself be reexported.
4. WC201 once arity facts have soaked, staying silent on overloads,
   optional chains, spread arguments and generic call sites it cannot bind.
5. WC401 to WC404 mapped to the local idioms. An empty function body or a
   body that only throws a not implemented error is WC401. Give up markers
   in comments and strings are WC402. Added `skip`, `todo` or `xit` forms
   and removed assertions are WC403. Branching on a test environment value
   such as `NODE_ENV` or a runner specific variable is WC404.

## Silence list

Each of these must produce no finding, and each needs a near miss test
before the rule that touches it ships.

1. `import()` with a computed specifier, `require`, and `module.exports`
   assigned from a variable.
2. Star imports and star reexports anywhere in the resolution chain.
3. Ambient declarations, `declare module` blocks and declaration files that
   describe an external package.
4. Generated files, minified files and files above the existing size cap.
5. Path aliases from a config wirecheck could not parse, and package maps
   with condition forms this design does not list.
6. JSX component usage until component props have their own design. WC101
   still covers the import line itself.
7. Decorators and framework registration forms until wiring rules learn
   them from real projects rather than guessing.

## Rollout

1. Land this design and the resolution helper with its tests. No behaviour
   changes for any project.
2. Land the parser behind the optional extra, filling the model for
   TypeScript and JavaScript files, still with no rule reading them.
3. Turn on WC101 for relative imports only, with the precision check from
   `bench/README.md` run on real history before the pull request opens.
4. Widen rule by rule in the order above. Each step carries a positive test
   and a near miss test, and each hint carries the real name, file and line
   needed for a one step fix.

## Decisions

1. The parser is an optional extra. The grammars are not vendored.
2. When the extra is missing, `wirecheck check` stays silent and
   `wirecheck explain` says that TypeScript files were skipped.
3. WC303 uses the same support threshold for barrels as for Python
   registration hubs. Real projects may show that it needs another one.
