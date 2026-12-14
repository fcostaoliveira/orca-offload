//! Tiny fixtures exercise byte limits without constructing multi-GiB archives.
use super::*;

#[test]
fn bounded_copy_accepts_exact_limit_and_stops_after_first_excess_byte() {
    let mut exact = io::Cursor::new(b"abc");
    let mut output = Vec::new();
    assert_eq!(copy_limited(&mut exact, &mut output, 3).unwrap(), 3);
    assert_eq!(output, b"abc");

    let mut excess = io::Cursor::new(b"abcdef");
    let error = copy_limited(&mut excess, &mut io::sink(), 3).unwrap_err();
    assert!(error.to_string().contains("snapshot exceeds byte limit"));
    assert_eq!(excess.position(), 4);
}

#[test]
fn path_components_reject_parent_and_git_but_preserve_literal_unicode() {
    for rejected in [
        "../fixture",
        "notes/../fixture",
        ".GIT/config",
        "notes/.git/config",
    ] {
        assert!(safe_relative(rejected).is_err(), "{rejected}");
    }
    // Unicode letters are literal filenames, never normalized into .git here.
    assert!(safe_relative("notes/ｇｉｔ.txt").is_ok());
    assert!(safe_relative("notes/café.txt").is_ok());
}

fn unicode_path_cases() -> Value {
    serde_json::from_str(include_str!("../tests/path_validation_cases.json")).unwrap()
}

#[test]
fn canonical_and_unicode_manifest_path_contract() {
    let cases = unicode_path_cases();
    for rejected in cases["rejected"].as_array().unwrap() {
        let name = rejected.as_str().unwrap();
        assert!(safe_relative(name).is_err(), "{name:?}");
    }
    for allowed in cases["allowed"].as_array().unwrap() {
        let name = allowed.as_str().unwrap();
        assert!(safe_relative(name).is_ok(), "{name:?}");
    }
}

#[test]
fn git_hfs_equivalent_components_are_rejected_statically() {
    let cases = unicode_path_cases();
    let mut ignored = String::new();
    for codepoint in cases["hfs_ignored_codepoints"].as_array().unwrap() {
        let c = char::from_u32(codepoint.as_u64().unwrap() as u32).unwrap();
        ignored.push(c);
        for position in 0..=4 {
            let mut component = String::from(".GiT");
            component.insert(position, c);
            for name in [component.clone(), format!("notes/{component}/readme.txt")] {
                assert!(safe_relative(&name).is_err(), "{name:?}");
            }
        }
    }
    assert!(safe_relative(&format!("{ignored}.git{ignored}")).is_err());
    for codepoint in cases["non_ignored_codepoints"].as_array().unwrap() {
        let c = char::from_u32(codepoint.as_u64().unwrap() as u32).unwrap();
        let name = format!("notes/.g{c}it/readme.txt");
        assert!(safe_relative(&name).is_ok(), "{name:?}");
    }
}

#[test]
fn positive_unicode_files_round_trip_on_this_filesystem() {
    // Test ordinary files only. Composed/decomposed names get separate dirs;
    // their distinct UTF-8 bytes need not identify distinct filesystem objects.
    for name in [
        "café.txt",
        "cafe\u{301}.txt",
        "日本語.txt",
        "ملف.txt",
        "می\u{200c}روم.txt",
        "🦀.txt",
    ] {
        let directory = tempfile::tempdir().unwrap();
        safe_relative(name).unwrap();
        let file = directory.path().join(name);
        fs::write(&file, b"harmless unicode fixture").unwrap();
        assert_eq!(fs::read(&file).unwrap(), b"harmless unicode fixture");
    }
    let directory = tempfile::tempdir().unwrap();
    let cases = unicode_path_cases();
    let names = cases["distinct_files"].as_array().unwrap();
    for (index, name) in names.iter().enumerate() {
        let name = name.as_str().unwrap();
        safe_relative(name).unwrap();
        fs::write(directory.path().join(name), index.to_string()).unwrap();
    }
    for (index, name) in names.iter().enumerate() {
        assert_eq!(
            fs::read(directory.path().join(name.as_str().unwrap())).unwrap(),
            index.to_string().as_bytes()
        );
    }
}

#[test]
fn member_declared_and_actual_sizes_must_match() {
    // Inject ordinary bytes and metadata at the reader boundary. No ZIP header
    // manipulation or large compressed payload is needed to exercise the guard.
    let mut exact = Vec::new();
    copy_declared_member(io::Cursor::new(b"abc"), &mut exact, "fixture", 3, 5).unwrap();
    assert_eq!(exact, b"abc");

    let short = copy_declared_member(io::Cursor::new(b"abc"), &mut io::sink(), "fixture", 4, 5)
        .unwrap_err();
    assert!(short.to_string().contains("ZIP member size mismatch"));

    let mut longer = io::Cursor::new(b"abcdef");
    let long = copy_declared_member(&mut longer, &mut io::sink(), "fixture", 2, 5).unwrap_err();
    assert!(long.to_string().contains("snapshot exceeds byte limit"));
    assert_eq!(longer.position(), 3); // Stops at the first excess byte.

    let mut unread = io::Cursor::new(b"abc");
    let oversized =
        copy_declared_member(&mut unread, &mut io::sink(), "fixture", 6, 5).unwrap_err();
    assert!(oversized
        .to_string()
        .contains("ZIP member exceeds size limit"));
    assert_eq!(unread.position(), 0);
}

#[test]
fn expanded_member_sizes_accumulate_to_an_injected_limit() {
    let mut total = 0;
    for member_size in [2, 0, 3] {
        total = checked_expanded_size(total, member_size, 5).unwrap();
    }
    assert_eq!(total, 5);
    assert!(checked_expanded_size(total, 1, 5)
        .unwrap_err()
        .to_string()
        .contains("expanded snapshot exceeds limit"));
    assert!(checked_expanded_size(u64::MAX, 1, u64::MAX)
        .unwrap_err()
        .to_string()
        .contains("ZIP size overflow"));
}

#[test]
fn archive_directory_budget_is_independent_of_payload_size() {
    use std::io::Write;
    let file = tempfile::tempfile().unwrap();
    let mut writer = ZipWriter::new(file);
    writer
        .start_file("fixture.txt", SimpleFileOptions::default())
        .unwrap();
    writer.write_all(b"ordinary content").unwrap();
    let archive = writer.finish().unwrap();
    let zip = open_archive(archive.try_clone().unwrap()).unwrap();
    let directory_bytes = archive.metadata().unwrap().len() - zip.central_directory_start();
    assert!(bounded_archive(archive.try_clone().unwrap(), directory_bytes).is_ok());
    let error = bounded_archive(archive, directory_bytes - 1).unwrap_err();
    assert!(error
        .to_string()
        .contains("ZIP directory exceeds byte limit"));
}

fn paths(names: &[&str]) -> std::collections::BTreeSet<Vec<u8>> {
    names.iter().map(|name| name.as_bytes().to_vec()).collect()
}

fn pair(a: &str, b: &str) -> (String, String) {
    (a.to_owned(), b.to_owned())
}

#[test]
fn case_insensitive_destinations_cannot_hold_paths_that_fold_together() {
    let collisions = |names: &[&str]| safety::collisions(&paths(names), true, true);
    assert_eq!(
        collisions(&["README", "Readme", "src/a"]),
        [pair("README", "Readme")]
    );
    // A differently cased parent still names one file.
    assert_eq!(
        collisions(&["Lib/Mod.rs", "lib/mod.rs"]),
        [pair("Lib/Mod.rs", "lib/mod.rs")]
    );
    // A file and a directory cannot share one folded name.
    assert_eq!(
        collisions(&["Build", "build/out"]),
        [pair("Build", "build/")]
    );
    // Full case folding, which lowercasing alone misses.
    assert_eq!(
        collisions(&["STRASSE", "Stra\u{df}e"]),
        [pair("STRASSE", "Stra\u{df}e")]
    );
}

#[test]
fn normalization_insensitive_destinations_cannot_hold_both_spellings_of_a_name() {
    let (composed, decomposed) = ("caf\u{e9}.txt", "cafe\u{301}.txt");
    for case in [true, false] {
        assert_eq!(
            safety::collisions(&paths(&[composed, decomposed]), case, true),
            [pair(decomposed, composed)]
        );
    }
    // Case and normalization together, a directory against a file, and
    // singleton equivalents: the Kelvin sign and the angstrom sign.
    let collisions = |names: &[&str]| safety::collisions(&paths(names), true, true);
    assert_eq!(
        collisions(&["CAFE\u{301}", "caf\u{e9}"]),
        [pair("CAFE\u{301}", "caf\u{e9}")]
    );
    assert_eq!(
        collisions(&["caf\u{e9}", "cafe\u{301}/menu"]),
        [pair("caf\u{e9}", "cafe\u{301}/")]
    );
    assert_eq!(collisions(&["\u{212a}", "k"]), [pair("k", "\u{212a}")]);
    assert_eq!(
        collisions(&["\u{c5}", "\u{212b}"]),
        [pair("\u{c5}", "\u{212b}")]
    );
    // A filesystem that compares bytes holds both.
    assert!(safety::collisions(&paths(&[composed, decomposed, "A", "a"]), false, false).is_empty());
    assert!(safety::collisions(&paths(&[composed, decomposed]), true, false).is_empty());
}

#[test]
fn ordinary_trees_have_no_collisions() {
    // Differently spelled directories merge without losing a file, and a file
    // replaced by a directory of the same name is an ordinary change.
    assert!(safety::collisions(
        &paths(&[
            "Lib/a",
            "lib/b",
            "docs",
            "docs/index.md",
            "a/b/c",
            "a/b/d",
            "caf\u{e9}/x",
            "cafe\u{301}/y"
        ]),
        true,
        true
    )
    .is_empty());
}

#[test]
fn old_destination_helper_is_refused_by_name() {
    let error = safety::reported(&json!({"head": "x", "origin": "y"})).unwrap_err();
    assert!(error.to_string().contains("destination helper is older"));
    // A reply without the normalization report predates that check.
    let partial = json!({"capabilities": {"case_insensitive": true, "utf8_names_only": false}});
    assert!(safety::reported(&partial).is_err());
    let reply = json!({"capabilities": {"case_insensitive": true,
        "normalization_insensitive": true, "utf8_names_only": false}});
    assert_eq!(safety::reported(&reply).unwrap(), reply["capabilities"]);
}

#[test]
fn manifest_branch_is_optional_and_bounded() {
    assert_eq!(safety::manifest_branch(&json!({})).unwrap(), None);
    assert_eq!(
        safety::manifest_branch(&json!({"branch": null})).unwrap(),
        None
    );
    assert_eq!(
        safety::manifest_branch(&json!({"branch": "feature/x"})).unwrap(),
        Some("feature/x")
    );
    for rejected in [
        json!(""),
        json!("-D"),
        json!("a\nb"),
        json!(7),
        json!("x".repeat(256)),
    ] {
        assert!(safety::manifest_branch(&json!({"branch": rejected})).is_err());
    }
}

#[test]
fn destination_agent_pass_requires_a_recent_valid_timestamp() {
    assert!(fresh_agent_doctor_pass(&json!(100), 100));
    assert!(fresh_agent_doctor_pass(&json!(41), 100));
    for at in [
        json!(101),
        json!(40),
        json!("100"),
        json!(-1),
        json!(99.5),
        Value::Null,
    ] {
        assert!(!fresh_agent_doctor_pass(&at, 100), "{at}");
    }
    assert!(!fresh_agent_doctor_pass(&json!(100), 0));
    assert!(!fresh_agent_doctor_pass(&json!(0), 0));
}
