from upnote_to_apple_notes.cli import build_parser


def test_build_parser_exposes_expected_subcommands():
    parser = build_parser()
    subparsers = next(
        action for action in parser._actions if getattr(action, "choices", None)
    )

    assert set(subparsers.choices) == {
        "discover",
        "extract",
        "import",
        "resume",
        "report",
        "accounts",
        "preflight",
        "verify",
        "migrate",
        "rollback",
    }


def test_migrate_parser_exposes_canary_option():
    args = build_parser().parse_args(
        ["migrate", "--export-root", "export", "--canary", "5"]
    )

    assert args.canary == 5


def test_parsers_expose_db_path_timeout_and_retries_options():
    parser = build_parser()
    extract_args = parser.parse_args(
        ["extract", "--export-root", "export", "--db-path", "/tmp/UpNote.sqlite"]
    )
    import_args = parser.parse_args(
        [
            "import",
            "--export-root",
            "export",
            "--timeout",
            "45",
            "--retries",
            "4",
        ]
    )

    assert str(extract_args.db_path) == "/tmp/UpNote.sqlite"
    assert import_args.timeout == 45.0
    assert import_args.retries == 4
