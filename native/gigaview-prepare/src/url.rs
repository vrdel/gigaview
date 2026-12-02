use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};

#[derive(Clone, Debug, Eq, PartialEq, Hash)]
pub struct GigaviewUrl {
    protocol: String,
    payload: String,
    plugin: Option<String>,
    plugin_payload: Option<String>,
}

impl GigaviewUrl {
    pub fn from_filename(input: &str, preserve_symlink_name: bool) -> Result<Self> {
        let path = Path::new(input);
        let payload = if preserve_symlink_name {
            absolutize_lexically(path)?
        } else {
            fs::canonicalize(path).with_context(|| format!("could not resolve {}", input))?
        };

        Ok(Self {
            protocol: "file".to_owned(),
            payload: payload.to_string_lossy().into_owned(),
            plugin: None,
            plugin_payload: None,
        })
    }

    pub fn from_database_url(url: &str) -> Result<Self> {
        if Self::is_url(url) {
            Self::from_url_string(url)
        } else {
            Ok(Self {
                protocol: "file".to_owned(),
                payload: url.to_owned(),
                plugin: None,
                plugin_payload: None,
            })
        }
    }

    pub fn from_url_string(url: &str) -> Result<Self> {
        let Some((protocol, rest)) = url.split_once("://") else {
            bail!("invalid URL: {url}");
        };
        let (payload, plugin, plugin_payload) = if let Some(plugin_marker) = rest.find("//") {
            let payload = rest[..plugin_marker].to_owned();
            let plugin_rest = &rest[plugin_marker + 2..];
            let Some((plugin, plugin_payload)) = plugin_rest.split_once(':') else {
                bail!("invalid plugin URL: {url}");
            };
            (
                payload,
                Some(plugin.to_owned()),
                Some(plugin_payload.to_owned()),
            )
        } else {
            (rest.to_owned(), None, None)
        };

        Ok(Self {
            protocol: protocol.to_owned(),
            payload,
            plugin,
            plugin_payload,
        })
    }

    pub fn is_url(input: &str) -> bool {
        let Some((scheme, _)) = input.split_once("://") else {
            return false;
        };
        !scheme.is_empty() && scheme.bytes().all(|b| b.is_ascii_lowercase())
    }

    pub fn str(&self) -> String {
        let base = format!("{}://{}", self.protocol, self.payload);
        match (&self.plugin, &self.plugin_payload) {
            (Some(plugin), Some(payload)) => format!("{base}//{plugin}:{payload}"),
            _ => base,
        }
    }

    pub fn database_str(&self) -> String {
        if self.protocol == "file" && self.plugin.is_none() {
            self.payload.clone()
        } else {
            self.str()
        }
    }

    pub fn stdio_name(&self) -> Option<&str> {
        if self.protocol == "file" && self.plugin.is_none() {
            Some(&self.payload)
        } else {
            None
        }
    }
}

fn absolutize_lexically(path: &Path) -> Result<PathBuf> {
    let full = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let mut out = PathBuf::new();
    for component in full.components() {
        match component {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    Ok(out)
}
