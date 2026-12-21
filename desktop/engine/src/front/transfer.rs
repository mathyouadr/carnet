//! Transfers between the server and a `.carnet` file: not in this part of the front yet (the export and the send
//! answer 501 until the transfer module lands).

use crate::{Bundle, Engine};

const LATER: &str = "transfers between the server and a file are not available yet";

pub(crate) fn fetch_subtree(_sh: &super::Shared, _cookie: Option<&str>, _root: &str) -> Result<Bundle, String> {
    Err(LATER.into())
}

pub(crate) fn send(_sh: &super::Shared, _cookie: Option<&str>, _eng: &Engine) -> Result<String, String> {
    Err(LATER.into())
}
