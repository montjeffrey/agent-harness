"""Every way a command line names a file it changes, and the ones that only read.

The commands are never run. A table below is one command per line, so that a
form somebody meets later is one line more.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from harness import shell_writes
from harness.found_files import NO, PERHAPS, YES
from harness.shell_writes import Dropped, Writes, writes


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in ("src/app.py", "src/util.py", "docs/guide.md", "docs/api/ref.md", "README.md", "new/app.py", "web/a.ts"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    return tmp_path


def _touches(found: Writes, target: Path) -> int:
    """How sure it is that this file changes."""
    if any(path == target or path in target.parents for path in found.paths):
        return YES
    return max((one.picks_in(target) for one in found.found), default=NO)


CHANGES_APP = r'''
echo x > src/app.py
echo x >> src/app.py
echo x >| src/app.py
echo x>src/app.py
make &> src/app.py
make 2>src/app.py
echo a; echo b && echo x > ./src/../src/app.py
echo 'a' "b" > 'src/app.py'
cat a.txt | tee -a src/app.py
cat a.txt | sponge src/app.py
sed -i 's/a/b/' src/app.py
sed -i.bak -e 's/a/b/' src/app.py
sed -Ei 's/a/b/' src/app.py
sed --in-place 's/a/b/' src/app.py
perl -pi -e 's/a/b/' src/app.py
perl -0pi -e 's/a/b/' src/app.py
yq -i '.a = 1' src/app.py
yq eval -i '.a = 1' src/app.py
gawk -i inplace '{print}' src/app.py
sd a b src/app.py
cp other.py src/app.py
cp lib/app.py src/
cp lib/app.py src
cp -t src lib/app.py
cp -vt src lib/app.py
cp -T new/app.py src/app.py
cp -rT new src
cp src/app.py{.bak,}
chmod +x src/app.py
chmod -x src/app.py
chmod -R go-w src
mv src/app.py old.py
mv src/app.py{,.bak}
rsync -a new/ src/
rsync -a new/app.py src/
rsync -a --delete new/ src
rm -f src/app.py
rm -r src
rm src/*.py
rm src/{app,util}.py
truncate -s 0 src/app.py
touch src/app.py
dd if=/dev/zero of=src/app.py
sort -o src/app.py list
uv pip compile list.in -o src/app.py
curl -sS https://example.test/x -o src/app.py
curl https://example.test/x -osrc/app.py
curl -fsSLo src/app.py https://example.test/x
curl --output=src/app.py https://example.test/x
cd src && curl -sSO https://example.test/app.py
wget -qO src/app.py https://example.test/x
wget -P src https://example.test/app.py
git checkout HEAD~1 src/app.py
git restore --source HEAD~1 src/app.py
git checkout HEAD~1 -- ':/src/app.py'
cd docs && git restore -s HEAD~1 ':(top)src/app.py'
git rm src/app.py
git rm -r 'src/*.py'
git mv src/app.py src/b.py
git worktree remove --force src
cd src && echo x > app.py
cd src && cd - && echo x > src/app.py
cd -P -- src && echo x > app.py
(cd docs; ls); echo x > src/app.py
(cd src && echo x > app.py)
cd docs && echo x > "$PWD/../src/app.py"
pushd docs && popd && echo x > src/app.py
cd docs | cat; echo x > src/app.py
echo docs | cd docs; echo x > src/app.py
echo a | (cat); cd src && echo x > app.py
echo a | { cd docs; cat; }; echo x > src/app.py
echo a | while read -r f; do cd docs; done; echo x > src/app.py
for f in a; do cd docs; done | cat; echo x > src/app.py
{ cd docs; ls; } > src/app.py
F=src/app.py; echo x > $F
export F=src/app.py; echo x > "${F}"
F=src/app.py; rm "${F:?}"
F=src/app.py.bak; mv x "${F%.bak}"
F=lib/app.py; echo x > "src/${F##*/}"
F="src/app.py src/util.py"; rm $F
F=(src/util.py src/app.py); rm "${F[@]}"
F=(src/util.py src/app.py); rm "${F[1]}"
F=$(echo src/app.py); echo x > "$F"
echo x > "${UNSET:-src/app.py}"
for f in src/util.py src/app.py; do sed -i s/a/b/ "$f"; done
for f in src/*.py; do sed -i s/a/b/ "$f"; done
for f in util app; do echo x > "src/$f.py"; done
cd new && for f in *.py; do cp "$f" "../src/$f"; done
printf '%s\n' src/util.py src/app.py | while IFS= read -r f; do rm "$f"; done
mapfile -t F < <(printf '%s\n' src/util.py src/app.py); rm "${F[@]}"
f() { rm src/app.py; }; f
f() { rm "$1"; }; f src/app.py
function f { cd "$1"; rm "${2:-app.py}"; }; f src
f() { for one in "$@"; do rm "$one"; done; }; f src/util.py src/app.py
f() { D=src; }; D=docs; f; rm $D/app.py
f() { rm app.py; }; cd src; f
f() { rm src/app.py; }; trap f EXIT
trap 'rm src/app.py' EXIT
f() { for one; do rm "$one"; done; }; f src/util.py src/app.py
set -- docs/guide.md src/app.py; rm "$2"
for pair in "docs/guide.md src/app.py" "README.md src/util.py"; do set -- $pair; cp "$1" "$2"; done
sh -c 'rm "$1"' _ src/app.py
case a in a|b) cd src; rm app.py;; esac
cd src && { sleep 0 & } && rm app.py
while read -r f; do rm "$f"; done < <(printf '%s\n' src/util.py src/app.py)
while read -r f; do rm "$f"; done <<< src/app.py
case $1 in a) rm src/app.py;; esac
if true; then echo x > src/app.py; fi
while true; do echo x >> src/app.py; sleep 1; done
{ echo a; echo b; } > src/app.py
! rm src/app.py
time rm src/app.py
bash -c 'echo x > src/app.py'
bash -lc "cd src; echo x > app.py"
sudo env A=1 timeout 5 sh -c 'echo x > src/app.py'
nohup nice -n 5 rm src/app.py &
eval 'echo x > src/app.py'
echo 'rm src/app.py' | sh
echo $(echo x > src/app.py)
echo `echo x > src/app.py`
diff <(rm src/app.py) README.md
echo src/app.py | xargs rm
printf '%s\n' src/util.py src/app.py | xargs rm
printf 'src/%s.py\n' util app | xargs rm
printf 'src/util.py\nsrc/app.py\n' | xargs rm
echo src/app.py | xargs -I{} sed -i s/a/b/ {}
ruff format src/app.py
ruff check src --fix
ruff check --fix
black src
black . -q --config pyproject.toml
black src --line-length 100
isort src/app.py
python -m black src/app.py
npx prettier --write src/app.py
npx prettier -w src/app.py
npx --yes prettier@3 --write src/app.py
npx @biomejs/biome@2.0.1 format --write src/app.py
pnpm exec prettier --write src/app.py
npx prettier --write "src/{app,util}.py"
yarn prettier --write src/app.py
uv run ruff format src
uv run --frozen --with x ruff format src
poetry run -q black src/app.py
uvx --from ruff ruff format src
find src -name '*.py' -delete
find . -path './src/*' -delete
find src -type f -delete
find -L src -type f -delete
find src -name '*.py' -exec sed -i s/a/b/ {} +
find . -name src -exec rm -r {} +
find src -name '*.py' -exec sh -c 'sed -i s/a/b/ "$1"' _ {} \;
find src -name '*.py' -exec sh -c 'for f; do sed -i s/a/b/ "$f"; done' _ {} +
find . -name node_modules -prune -o -name '*.py' -exec sed -i s/a/b/ {} +
find . ! -name '*.md' -type f -delete
find . -type f -exec black {} +
python3 -W ignore -m black src/app.py
python3 -c "open('src/app.py', 'w').write('x')"
cd src && python3 -c "open('app.py', 'w').write('x')"
node -e "require('fs').writeFileSync('src/app.py', 'x')"
'''.strip().splitlines() + [
    'D=src\necho x > "${D}/app.py"',
    "bash <<'EOF'\necho x > src/app.py\nEOF",
    "cat > src/app.py <<'EOF'\nhello > world\nEOF",
    "cat <<EOF > src/app.py\nhello\nEOF",
    "cat <<-EOF\n\thello\n\tEOF\nrm src/app.py",
    "ls \\\n  > src/app.py",
    "echo src/app.py |\n  xargs rm",
    "# a note\necho x > src/app.py",
    "cat > /tmp/x.diff <<'EOF'\n--- a/src/app.py\n+++ b/src/app.py\nEOF\ngit apply /tmp/x.diff",
    "cat > /tmp/x.py <<'EOF' && python3 /tmp/x.py\nopen('src/app.py', 'w')\nEOF",
    "echo 'rm src/app.py' > /tmp/x.sh; bash /tmp/x.sh",
    "shopt -s globstar\nrm **/app.py",
    "while read -r f; do rm \"$f\"; done <<'EOF'\nsrc/util.py\nsrc/app.py\nEOF",
    "while read -r from to; do cp \"$from\" \"$to\"; done <<'EOF'\nREADME.md docs/guide.md\ndocs/guide.md src/app.py\nEOF",
    "for f in docs/guide.md README.md; do cat >> \"$f\" <<'EOF'; done\nmore\nEOF\nrm src/app.py",
    "patch -p1 <<'EOF'\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-x\n+y\nEOF",
    "git apply <<'EOF'\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-x\n+y\nEOF",
    # The end of `$( )` is after the heredoc in it, whatever the text of that holds.
    "git commit -m \"$(cat <<'EOF'\nfix: don't stop\nEOF\n)\" && echo x > src/app.py",
    "git commit -m \"$(cat <<'EOF'\n1) first ( and `more`\nEOF\n)\" && echo x > src/app.py",
    "echo $'it\\'s' && echo x > src/app.py",
]

LEAVES_APP = r'''
cat src/app.py
grep -n x src/app.py > /dev/null 2>&1
sed -n 1,20p src/app.py
sed 's/a/b/' src/app.py > /tmp/x
awk '$1 > 2' src/app.py
git diff -- src/app.py
git add src/app.py && git commit -m 'edit > src/app.py'
git log --oneline -5
git stash list
git clean -nd
git restore --staged src/app.py
git merge --abort
git apply --check fix.diff
git diff -- docs/guide.md | git apply -R
git show topic -- docs/guide.md | git apply
git mv -n src/app.py src/b.py
git checkout README.md
git checkout -b src/app.py
cp src/app.py /tmp/copy.py
cp {src/app.py,README.md} /tmp/
cp src/app.py src/copy.py
rsync -a src/ /tmp/src/
rsync -an new/ src/
echo 'rm src/app.py'
echo "x > src/app.py"
echo x > src/app.py.bak
# rm src/app.py
black src --exclude app
ruff format . --exclude src
ruff format . --exclude docs,src
isort . --skip src
npx prettier --write src
npx prettier --write "**/*.md" "!docs/**"
npx prettier --write "web/**/*.{ts,tsx}"
npx eslint src web --fix --ext .ts
npx eslint --fix web -c src/app.py
python3 -m json.tool src/app.py
python3 -c "import shutil; shutil.copy('src/app.py', 'docs')"
node -e "const f = 'src/app.py'; fs.writeFileSync(f.replace('src/', 'docs/'), 'x')"
rsync -t src/app.py docs/
cp -vt docs src/app.py
mv -ft src docs/guide.md
git rm src
rm src
touch src
chmod 755 src
cd src && cp x "$(dirname "$TARGET")/app.py"
printf '%s\n' README.md docs/guide.md | while read -r f; do sed -i s/a/b/ "$f"; done
f() { rm "$1/app.py"; }; f docs
f() { rm app.py; }; cd src; echo f
D=docs; f() { D=src; }; rm $D/app.py
yq '.a' src/app.py
sd -p a b src/app.py
isort --stdout src/app.py
isort -d src/app.py
clang-format --dry-run -i src/app.py
case a in a|b) cd docs;; esac; echo x > src/app.py
while read -r f; do sed -i s/a/b/ "$f"; done < <(git ls-files docs)
chmod --reference=src/app.py README.md
if [[ src/zzz > src/app.py ]]; then echo yes; fi
if (( N > src )); then echo yes; fi
echo $(( 3 > src ))
cd && echo x > src/app.py
ruff check src/app.py
black --check src/app.py
black --version
command -v black
isort -c src
prettier --check .
ls src | xargs -I{} cp src/{} /tmp/backup/
ls docs/*.md | xargs rm
grep -rl x docs | xargs sed -i s/a/b/
grep -l x *.py | xargs sed -i s/a/b/
grep -rl --include='*.css' x . | xargs sed -i s/a/b/
rg -l x -g '*.{ts,md}' | xargs sed -i s/a/b/
rg -l x -t markdown | xargs sed -i s/a/b/
rg -l x -g '!src' | xargs sed -i s/a/b/
git ls-files '*.md' | xargs sed -i s/a/b/
git ls-files ':!src' | xargs sed -i s/a/b/
git diff --name-only | xargs npx prettier --write
printf '%s\n' README.md | xargs rm
patch --dry-run -p1 < fix.diff
find src -name '*.py' -exec grep x {} +
find . -name '*.pyc' -delete
find -L docs -name '*.py' -delete
find . -type d -name __pycache__ -exec rm -r {} +
find . -name '*.py' -exec cp {} /tmp/backup/ \;
find . -type d -empty -delete
find . -name src -prune -o -name '*.md' -delete
find . -path ./src -prune -o -name '*.py' -delete
find . -mindepth 3 -name '*.py' -delete
find . -type f -exec npx prettier --write {} +
find . -name '*.py' -exec grep -q x {} \; -print
python3 run.py -m black src/app.py
python -m pytest -q src/app.py
python3 -c "print(open('src/app.py').read())"
python3 -c "from pathlib import Path; [p.write_text('x') for p in Path('.').glob('*.md')]"
python3 -c "from pathlib import Path; [p.write_text('x') for p in Path('.').glob('*.py')]"
python3 -c "from pathlib import Path; [p.write_text('x') for p in Path('docs').rglob('*')]"
python3 -c "import glob; [open(p, 'w') for p in glob.glob('**/*.md', recursive=True)]"
curl -s https://example.test/src/app.py
curl -XPOST https://example.test/src/app.py
cd src && wget -qO- https://example.test/app.py
tar -tf a.tar
tar -czf /tmp/a.tgz src
tar --exclude=node_modules -czf /tmp/a.tgz .
ls 2>&1 | head
test 1 -gt 0 && echo yes
eval "$(conda shell.bash hook)"
bash -c "$CMD"
bash scripts/run.sh
echo x > "$OUT"
rm "$TMPFILE"
W=$(mktemp -d); echo x > $W/app.py; rm $W/app.py
for i in 1 2 3; do pytest -q > /tmp/run_$i.log; done
tee /tmp/out-$(date +%s).log
'''.strip().splitlines() + [
    "cat <<'EOF'\nrm src/app.py\necho > src/app.py\nEOF",
    "cat > /tmp/x.sh <<'EOF'\nrm src/app.py\nEOF",
    "cat > /tmp/x.diff <<'EOF' && git apply /tmp/x.diff\n--- a/README.md\n+++ b/README.md\nEOF",
    "while read -r f; do sed -i s/a/b/ \"$f\"; done <<'EOF'\nREADME.md\ndocs/guide.md\nEOF",
    "while read -r f; do\n  sed -i s/a/b/ \"$f\"\ndone <<EOF\nREADME.md\nEOF\nwhile read -r f; do rm \"$f\"; done <<< docs/guide.md",
    "git commit -m \"$(cat <<'EOF'\nThe hook didn't see (Claude's) `rm src/app.py`\na) then > src/app.py\nEOF\n)\"",
]


@pytest.mark.parametrize("command", CHANGES_APP)
def test_the_written_file_is_found(tree: Path, command: str) -> None:
    found = writes(command, tree)
    assert _touches(found, tree / "src" / "app.py") == YES, found


@pytest.mark.parametrize("command", LEAVES_APP)
def test_a_command_that_leaves_the_file_alone_is_quiet(tree: Path, command: str) -> None:
    found = writes(command, tree)
    assert _touches(found, tree / "src" / "app.py") == NO, found
    assert not any(place.is_relative_to(tree) for place in found.within), found
    assert not any("src/app.py" in one.paths or not one.paths for one in found.dropped), found


@pytest.mark.parametrize(
    ("command", "folder"),
    [
        ("echo x > docs/notes-$(date +%s).md", "docs"),
        ('echo x > "docs/${NAME}.md"', "docs"),
        ("cd docs && echo x > ./$NAME.md", "docs"),
        ("tar -xzf a.tgz -C docs", "docs"),
        ("tar xf a.tar", "."),
        ("unzip -o a.zip -d docs", "docs"),
        ('cp "$F" docs/', "docs"),
    ],
)
def test_a_computed_name_is_known_by_its_folder(tree: Path, command: str, folder: str) -> None:
    found = writes(command, tree)
    assert found.within == {tree / folder} and not found.paths and not found.found


@pytest.mark.parametrize(
    "command",
    r'''
git ls-files | xargs sed -i s/a/b/
git ls-files -z src | xargs -0 sed -i s/a/b/
git ls-files | xargs -I{} sed -i s/a/b/ {}
git ls-files '*.py' ':!docs' | xargs rm
rm $(git ls-files src)
sed -i s/a/b/ `grep -rl value src`
grep -l value src/*.py | xargs sed -i s/a/b/
cd src && grep -l value *.py | xargs sed -i s/a/b/
cd src && ls *.py | xargs rm
cd src && ls | xargs rm
mapfile -t F < <(git ls-files 'src/*.py'); sed -i s/a/b/ "${F[@]}"
rg -l x -g '*.{py,md}' | xargs sed -i s/a/b/
rg -l x -t python | xargs sed -i s/a/b/
git checkout HEAD~1 -- 'src/*.py'
git diff src | git apply -R
while read -r f; do sed -i s/a/b/ "$f"; done < <(git ls-files src)
while read -r f; do sed -i s/a/b/ "$f"; done < names.txt
python3 -c "from pathlib import Path; [p.write_text('x') for p in Path('.').rglob('*.py')]"
python3 -c "import glob; [open(p, 'w') for p in glob.glob('src/*.py')]"
ls src/*.py | grep -v util | xargs rm
cat list.txt | xargs rm
git ls-files | while read -r f; do sed -i s/a/b/ "$f"; done
git ls-files | while read -r f; do sed s/a/b/ "$f" > "$f.tmp" && mv "$f.tmp" "$f"; done
for f in $(git diff --name-only); do sed -i s/a/b/ "$f"; done
for f in $(git ls-files src); do echo x >> "$f"; done
for f in $(cat list.txt); do cp README.md "$f"; done
find src -name '*.py' | xargs black
find src -name '*.py' -print0 | xargs -0 black
find . -name '*.py' -newer x -delete
find . -type f -exec grep -q x {} \; -exec sed -i s/a/b/ {} +
patch -p1 < missing.diff
git diff > /tmp/x.diff; git apply /tmp/x.diff
'''.strip().splitlines(),
)
def test_files_out_of_a_list_only_the_running_command_knows_are_possible(tree: Path, command: str) -> None:
    found = writes(command, tree)
    assert _touches(found, tree / "src" / "app.py") == PERHAPS, found
    assert not found.within, found


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("npx prettier --write web/**/*.ts", YES),  # one folder further down, so the program gets the pattern itself
        ("npx prettier --write 'web/**/*.ts'", YES),
        ("npx prettier --write '{web,docs,src,new}/**/*.{ts,tsx,js,jsx,md,mdx,css,scss,json,yml}'", YES),
        ("touch web/x/b.ts && npx prettier --write web/**/*.ts", YES),
        ("npx prettier --write web/*/*.ts", NO),
        ("npx prettier --write docs/**/*.ts", NO),
    ],
)
def test_a_formatter_expands_a_pattern_that_the_shell_leaves(tree: Path, command: str, expected: int) -> None:
    (tree / "web" / "deep" / "er").mkdir(parents=True)
    (tree / "web" / "deep" / "er" / "c.ts").write_text("x\n", encoding="utf-8")
    assert _touches(writes(command, tree), tree / "web" / "deep" / "er" / "c.ts") == expected


def test_two_stars_stand_for_folders_where_the_shell_says_so(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deep = tree / "docs" / "api" / "ref.md"
    assert _touches(writes("rm **/ref.md", tree), deep) == NO
    monkeypatch.setenv("SHELL", "/bin/zsh")
    assert _touches(writes("rm **/ref.md", tree), deep) == YES
    assert _touches(writes('for f in **/*.md; do rm "$f"; done', tree), deep) == YES


@pytest.mark.parametrize(
    ("listed", "states"),
    [
        ("git diff --name-only", "unstaged"),
        ("git diff --name-only HEAD", "staged unstaged"),
        ("git diff --name-only --cached HEAD", "staged"),
        ("git diff --name-only -- '*.py'", "unstaged"),
        ("git diff --name-only | grep py", "unstaged"),
        ("git status --short | awk '{print $2}'", "staged unstaged new folders"),
        ("git ls-files -m", "unstaged"),
        ("git ls-files -o --exclude-standard", "new folders"),
        # Compared with another commit, or not at all: these name files without any such change.
        ("git diff --name-only main", ""),
        ("git diff --name-only main -- src", ""),
        ("git diff --name-only main...HEAD", ""),
        ("git ls-files", ""),
    ],
)
def test_a_list_of_changed_files_says_which(listed: str, states: str, tree: Path) -> None:
    assert {one.states for one in writes(f"{listed} | xargs black", tree).found} == {tuple(states.split())}


def test_a_patch_is_read_unless_the_command_writes_it_first(tree: Path) -> None:
    (tree / "x.diff").write_text("--- a/README.md\n+++ b/README.md\n", encoding="utf-8")
    assert writes("git apply x.diff", tree).paths == {tree / "README.md"}
    [found] = writes("git diff > x.diff; git apply x.diff", tree).found
    assert (found.root, found.sure) == (tree, False)


@pytest.mark.parametrize(
    ("command", "folder", "paths", "lost"),
    [
        ("git reset --hard HEAD~1", ".", "", "staged unstaged"),
        ("git reset --merge", ".", "", "staged"),
        ("cd src && git reset --hard", "src", "", "staged unstaged"),
        ("git -C src stash", "src", "", "staged unstaged"),
        ("git stash save wip", ".", "", "staged unstaged"),
        ("git stash push -um wip", ".", "", "staged unstaged new folders"),
        ("git stash -a", ".", "", "staged unstaged new ignored folders"),
        ("git stash --keep-index", ".", "", "unstaged"),
        ("git stash push --staged", ".", "", "staged"),
        ("git stash push -- src/app.py", ".", "src/app.py", "staged unstaged"),
        ("git stash push -- . ':!docs'", ".", ". :!docs", "staged unstaged"),
        ("git checkout -f main", ".", "", "staged unstaged"),
        ("git checkout -f src/app.py", ".", "src/app.py", "unstaged"),
        ("git switch --discard-changes main", ".", "", "staged unstaged"),
        ("git checkout -- .", ".", ".", "unstaged"),
        ("git checkout src/app.py src/util.py", ".", "src/app.py src/util.py", "unstaged"),
        ("git checkout --theirs src/app.py", ".", "src/app.py", "unstaged"),
        ("git checkout main", ".", "main", "unstaged"),  # a file, if there is one of that name
        ("git checkout HEAD -- src", ".", "src", "staged unstaged"),
        ("git restore --staged --worktree src", ".", "src", "staged unstaged"),
        ("cd src && git restore ..", "src", "..", "unstaged"),
        ('for f in $(git diff --name-only); do git checkout -- "$f"; done', ".", ".", "unstaged"),
        ("git clean -f", ".", ".", "new"),
        ("sudo git clean -fd", ".", ".", "new folders"),
        ("git clean -fdX", ".", ".", "ignored folders"),
        ("git clean -fdx docs", ".", "docs", "new ignored folders"),
    ],
)
def test_git_commands_that_drop_uncommitted_work_say_which(
    tree: Path, command: str, folder: str, paths: str, lost: str
) -> None:
    found = writes(command, tree)
    assert found == Writes(dropped={Dropped(tree / folder, tuple(paths.split()), frozenset(lost.split()))})


@pytest.mark.parametrize(
    "command",
    """
git pull --rebase
git merge x
git switch main
git switch docs
git checkout
git checkout -qb src
git checkout -b topic origin/main
git checkout -fb topic
git checkout "$BRANCH"
git stash pop
git stash list
git stash push -p -m wip
git checkout -p HEAD~1 -- src
git restore --patch src/app.py
git reset --soft HEAD~1
git restore --staged .
git clean -nd
git clean -fd -e src
git worktree list
""".strip().splitlines(),
)
def test_git_commands_that_drop_nothing_are_quiet(tree: Path, command: str) -> None:
    assert writes(command, tree) == Writes()


def test_a_version_out_of_another_commit_is_written(tree: Path) -> None:
    assert writes("git checkout main -- src/app.py", tree).paths == {tree / "src" / "app.py"}
    assert writes("git checkout main -- src", tree).within == {tree / "src"}
    assert writes("git restore -s HEAD~1 src docs/guide.md", tree).within == {tree / "src"}


@pytest.mark.parametrize(
    "command",
    r'''
Set-Content -Path src/app.py -Value x
Set-Content src\app.py x
Set-Content src\app.py x -ErrorAction Stop
[System.IO.File]::WriteAllText('src/app.py', $text)
[IO.File]::Delete("$PWD/src/app.py")
Get-Item src/app.py; <# a note #> Remove-Item src\app.py
[System.IO.File]::WriteAllText((Join-Path $PWD 'src\app.py'), $text)
[IO.File]::WriteAllText((Resolve-Path 'src/app.py'), $text)
Set-Content -Path (Join-Path $PWD 'src/app.py') -Value x
$p = Join-Path (Join-Path $PWD src) app.py; Set-Content $p $text
Remove-Item -Path (Join-Path -Path src -ChildPath app.py)
'x' | Out-File -FilePath src/app.py -Encoding utf8
Remove-Item src/app.py -Force
Copy-Item a.py -Destination src/app.py
Move-Item src/app.py src/b.py
Rename-Item src/app.py b.py
New-Item -Path src -Name app.py -ItemType File
'x' > src/app.py
Set-Location src; 'x' > app.py
Set-Location src | Out-Null; 'x' > app.py
$f = 'src/app.py'; Set-Content $f x
if ($true) { Clear-Content src/app.py }
python -c "open('src/app.py','w').write('x')"
'''.strip().splitlines(),
)
def test_powershell_writes_are_found(tree: Path, command: str) -> None:
    assert _touches(writes(command, tree, powershell=True), tree / "src" / "app.py") == YES


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Get-ChildItem src -Filter *.py | Remove-Item", PERHAPS),
        ("Get-ChildItem -Recurse -Include *.py | ForEach-Object { Remove-Item $_.FullName }", PERHAPS),
        ("gci src | Where-Object { $_.Length -gt 0 } | Remove-Item -Force", PERHAPS),
        ("gci src -Recurse | Move-Item -Destination old", PERHAPS),
        ("Remove-Item (Get-ChildItem src -Filter *.py)", PERHAPS),
        ("$files = Get-ChildItem src -Filter *.py; $files | Remove-Item", PERHAPS),
        ("$files = Get-ChildItem docs -Recurse; $files | Remove-Item", NO),
        ("$made = New-TemporaryFile; Remove-Item $made", NO),
        ("Remove-Item (New-TemporaryFile)", NO),
        ("Get-ChildItem src -Filter *.md | Remove-Item", NO),
        ("Get-ChildItem *.py | Remove-Item", NO),
        ("Get-ChildItem docs -Recurse | ForEach-Object { Remove-Item $_ }", NO),
    ],
)
def test_powershell_hands_files_on(tree: Path, command: str, expected: int) -> None:
    assert _touches(writes(command, tree, powershell=True), tree / "src" / "app.py") == expected


@pytest.mark.parametrize(
    "command",
    r'''
git status 2>$null
npm test *> $null
npm test 2>&1 | Out-Null
npm test 2>&1 | Tee-Object -Variable out
Get-Content src/app.py | Select-String x
$x = Get-Content src/app.py -Raw; $x.Length
if ($a -gt 2) { Write-Output y }
Remove-Item src/app.py -WhatIf
New-Item -ItemType Directory -Force -Path src | Out-Null
[System.IO.File]::ReadAllText('src/app.py')
'''.strip().splitlines(),
)
def test_powershell_commands_that_only_read_are_quiet(tree: Path, command: str) -> None:
    assert writes(command, tree, powershell=True) == Writes()


def test_powershell_doubles_a_quote_to_write_one(tree: Path) -> None:
    assert writes("Set-Content 'docs/it''s.md' x", tree, powershell=True).paths == {tree / "docs" / "it's.md"}


def test_powershell_reads_names_from_the_environment(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLACE", str(tree / "docs"))
    assert writes("npm test > $env:PLACE/out.txt", tree, powershell=True).paths == {tree / "docs" / "out.txt"}


def test_find_names_a_start_folder_as_the_shell_does(tree: Path) -> None:
    app = tree / "src" / "app.py"
    assert _touches(writes("find * -name src -delete", tree), app) == YES
    assert _touches(writes("find ./s* -path './src/app.py' -delete", tree), app) == YES
    assert _touches(writes("find s* -path './src/app.py' -delete", tree), app) == NO
    assert _touches(writes("cd docs && find ../src -path '../src/*' -delete", tree), app) == YES


def test_find_does_not_follow_a_link_that_is_its_start_folder(tree: Path) -> None:
    try:
        (tree / "link").symlink_to(tree / "src", target_is_directory=True)
    except OSError:
        pytest.skip("links need a right that this account does not have")
    app = tree / "src" / "app.py"
    assert _touches(writes("find link -name '*.py' -delete", tree), app) == NO
    assert _touches(writes("find link/ -name '*.py' -delete", tree), app) == YES


def test_git_bash_paths_are_read_as_windows_writes_them() -> None:
    native = shell_writes._native
    assert native("/c/Users/me/repo/a.py", windows=True) == "c:/Users/me/repo/a.py"
    assert native("/d", windows=True) == "d:/"
    assert native("/tmp/a.py", windows=True) == "/tmp/a.py"
    assert native("/c/Users", windows=False) == "/c/Users"


def test_a_name_outside_ascii_or_with_a_private_character_is_read(tree: Path) -> None:
    assert writes("echo x > 'docs/résumé.md'", tree).paths == {tree / "docs" / "résumé.md"}
    assert writes(f"echo x > docs/a{shell_writes.UNKNOWN}.md", tree).paths == {tree / "docs" / "a.md"}


@pytest.mark.parametrize(
    "command",
    ["echo 'a", 'echo "$(', "((", "<<", "`", "$", "a <<EOF", "> ", ")", "\\", "find -exec", "${", "[[", "case x in", "do", "done",
     "for", "xargs -I", "git -C", "tar", "python3 -c", "curl -o", "a=(", "@'\n", "echo x > 'a\x00b'", "}", "fi", "esac",
     "f() {", "{ }", "f() { }; f", "f() { f; }; f", "yq -i", "gawk -i", "uv run --with", "find -L", "trap", "read", "mapfile", "< <("],
)
@pytest.mark.parametrize("powershell", [False, True])
def test_a_broken_command_line_does_not_raise(tree: Path, command: str, powershell: bool) -> None:
    writes(command, tree, powershell=powershell)


@pytest.mark.parametrize(
    "command",
    [
        "a=xxxxxxxxxx;" + "a=$a$a;" * 60 + "echo x > $a",
        "a=(x y);" + 'a=("${a[@]}" "${a[@]}");' * 40,
        "for i in 1 2 3 4 5 6 7 8 9; do " * 12 + "echo x > $i" + "; done" * 12,
        "sudo " * 50_000 + "rm x",
        "cd a;" * 20_000,
        "$(" * 20_000,
        "((" * 20_000,
        "echo x > " + "{a,b}" * 2_000,
        "echo {" + "a," * 50_000,
        "${a:-" * 5_000 + "}" * 5_000,
        "patch -p0 <<E\n+++ " + "a/" * 5_000 + "x\nE",
        "find . -name x -delete; " * 5_000,
        "f() { f; f; }; f",
        "a() { :; }; " + "".join(f"{y}() {{ {x}; {x}; }}; " for x, y in zip("abcdefghijklmnopqrstuvwx", "bcdefghijklmnopqrstuvwxy")) + "y",
        "node -e '" + "x" * 60_000 + "'",
    ],
)
def test_no_input_holds_up_the_command(tree: Path, command: str) -> None:
    began = time.monotonic()
    writes(command, tree)
    assert time.monotonic() - began < 5  # well under a second here; the hook has ten


def test_what_was_found_before_a_limit_counts(tree: Path) -> None:
    assert tree / "a.txt" in writes("echo x > a.txt; " + "echo y > b.txt; " * 100_000, tree).paths
    searches = writes("".join(f"find . -name '*.{n}' -delete; " for n in range(1000)), tree).found
    assert 1 < len(searches) < 100  # each of them is looked up on the disk for each claim
