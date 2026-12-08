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
