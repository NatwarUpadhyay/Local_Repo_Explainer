"""Tests for the Go, Rust, and Java manifest parsers."""

from pathlib import Path

from backend.app.parsers.go_parser import GoParser
from backend.app.parsers.java_parser import JavaParser
from backend.app.parsers.rust_parser import RustParser


def write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# ---- Go -------------------------------------------------------------------


def test_go_mod_require_block(tmp_path):
    path = write(
        tmp_path,
        "go.mod",
        "module example.com/app\n\ngo 1.23\n\nrequire (\n"
        "\tgithub.com/redis/go-redis/v9 v9.7.0\n"
        "\tgithub.com/lib/pq v1.10.9 // indirect\n"
        ")\n",
    )
    deps = GoParser().parse_manifest(path)
    names = {d.name: d.version for d in deps}
    assert names["github.com/redis/go-redis/v9"] == "v9.7.0"
    assert names["github.com/lib/pq"] == "v1.10.9"


def test_go_mod_single_require(tmp_path):
    path = write(
        tmp_path,
        "go.mod",
        "module example.com/app\n\nrequire github.com/gin-gonic/gin v1.10.0\n",
    )
    deps = GoParser().parse_manifest(path)
    assert [(d.name, d.version) for d in deps] == [("github.com/gin-gonic/gin", "v1.10.0")]


def test_go_mod_missing_file_returns_empty(tmp_path):
    assert GoParser().parse_manifest(tmp_path / "go.mod") == []


def test_go_parser_metadata():
    parser = GoParser()
    assert "go.mod" in parser.get_manifest_files()
    assert ".go" in parser.get_file_extensions()


# ---- Rust -----------------------------------------------------------------


def test_cargo_toml_string_and_table_dependencies(tmp_path):
    path = write(
        tmp_path,
        "Cargo.toml",
        '[package]\nname = "demo"\nversion = "0.1.0"\n\n'
        '[dependencies]\nserde = "1"\nserde_json = { version = "1", features = ["derive"] }\n',
    )
    deps = RustParser().parse_manifest(path)
    versions = {d.name: d.version for d in deps}
    assert versions["serde"] == "1"
    assert versions["serde_json"] == "1"


def test_cargo_toml_dev_dependencies_marked(tmp_path):
    path = write(
        tmp_path,
        "Cargo.toml",
        '[package]\nname = "demo"\n\n[dependencies]\n\n[dev-dependencies]\npytest = "0.1"\n',
    )
    deps = RustParser().parse_manifest(path)
    dev = [d for d in deps if d.dev]
    assert [d.name for d in dev] == ["pytest"]


def test_rust_parser_metadata():
    parser = RustParser()
    assert "Cargo.toml" in parser.get_manifest_files()
    assert ".rs" in parser.get_file_extensions()


# ---- Java -----------------------------------------------------------------


def test_pom_xml_dependencies(tmp_path):
    path = write(
        tmp_path,
        "pom.xml",
        """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.example</groupId>
  <artifactId>demo</artifactId>
  <version>1.0</version>
  <dependencies>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-web</artifactId>
      <version>3.2.0</version>
    </dependency>
  </dependencies>
</project>
""",
    )
    deps = JavaParser().parse_manifest(path)
    assert len(deps) == 1
    assert "spring-boot-starter-web" in deps[0].name
    assert deps[0].version == "3.2.0"


def test_gradle_dependencies(tmp_path):
    path = write(
        tmp_path,
        "build.gradle",
        "dependencies {\n"
        "    implementation 'org.slf4j:slf4j-api:2.0.9'\n"
        "    testImplementation \"junit:junit:4.13.2\"\n"
        "}\n",
    )
    deps = JavaParser().parse_manifest(path)
    names = {d.name: d for d in deps}
    assert "org.slf4j:slf4j-api" in names
    assert names["org.slf4j:slf4j-api"].version == "2.0.9"
    assert names["junit:junit"].dev is True


def test_java_parser_metadata():
    parser = JavaParser()
    assert "pom.xml" in parser.get_manifest_files()
    assert ".java" in parser.get_file_extensions()
