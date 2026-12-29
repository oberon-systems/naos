use super::*;

struct Failing(ErrorKind);

impl Write for Failing {
    fn write(&mut self, _: &[u8]) -> io::Result<usize> {
        Err(self.0.into())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

#[test]
fn a_reader_that_left_is_not_an_error() {
    assert!(put(&mut Failing(ErrorKind::BrokenPipe), "alpha\n").is_ok());
}

#[test]
fn a_full_disk_is_an_error() {
    let err = put(&mut Failing(ErrorKind::StorageFull), "alpha\n").expect_err("full");
    assert_eq!(err.kind(), ErrorKind::StorageFull);
}

#[test]
fn the_text_is_written_as_it_is() {
    let mut out = Vec::new();
    put(&mut out, "alpha\nbeta").expect("put");
    assert_eq!(out, b"alpha\nbeta");
}
