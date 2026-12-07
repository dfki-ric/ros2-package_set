#!/usr/bin/env python3
"""Generate the package set's ubuntu.osdeps-<distro> and ros.osdeps-<distro>
from rosdep: the Python version of lib/rosdep_import.rb and of the import
part of init.rb, writing the same files.

  ubuntu.osdeps-<distro>  rosdep's base.yaml, python.yaml and ruby.yaml of the
                          latest https://github.com/ros/rosdistro tag of the
                          distribution, without the names in
                          rosdep.blacklist.yml
  ros.osdeps-<distro>     the distribution's released ROS packages
                          (<distro>/distribution.yaml on rosdistro's master),
                          as ros-<distro>-<name> Ubuntu packages

As init.rb, it imports only when one of the two files is missing, or with
--force (ROS_OSDEP_FORCE_UPDATE). Usage:

  lib/rosdep_import.py [--force] [--tag TAG] [DISTRO]

DISTRO defaults to the workspace's ROS_DISTRO ($AUTOPROJ_CONFIG_ROS_DISTRO,
then $ROS_DISTRO). It also works as a pybob init hook (AUTOPROJ_HOOK=init):
then it prints the config values init.rb sets (IMPORTED_ROS_OSDEPS, and
ROS_OSDEP_FORCE_UPDATE back to false) as YAML on stdout. Messages go to
stderr. Needs Python 3 and PyYAML (python3-yaml), and network access when it
imports.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

import yaml

try:
    Loader = yaml.CSafeLoader
except AttributeError:  # PyYAML without libyaml
    Loader = yaml.SafeLoader

PACKAGE_SET_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GIT_URL = "https://github.com/ros/rosdistro.git"
TAGS_URL = "https://api.github.com/repos/ros/rosdistro/tags?page={page}&per_page=100"
RAW_URL = "https://raw.githubusercontent.com/ros/rosdistro/refs/"
REFRESH = ("# If you need a refresh, call autoproj reconfigure or delete just this file and "
           "run autoproj update --config\n#\n")


def message(text):
    sys.stderr.write(text + "\n")


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as f:
        return f.read()


def ruby_inspect(value):
    """Ruby's Array#inspect / String#inspect, which "#{value}" in the Ruby
    importer writes for a list; the files must stay the same."""
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        out = []
        for i, ch in enumerate(value):
            if ch in "\"\\" or (ch == "#" and value[i + 1:i + 2] in ("{", "$", "@")):
                out.append("\\" + ch)
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\t":
                out.append("\\t")
            elif ord(ch) < 0x20 or ord(ch) == 0x7f:
                out.append("\\x%02X" % ord(ch))
            else:
                out.append(ch)
        return '"' + "".join(out) + '"'
    if isinstance(value, list):
        return "[" + ", ".join(ruby_inspect(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(ruby_inspect(k) + " => " + ruby_inspect(v)
                               for k, v in value.items()) + "}"
    return str(value)


def ruby_to_s(value):
    """"#{value}": a string as it is, anything else inspected."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return ruby_inspect(value)


def latest_tag(distro):
    """The newest tag <distro>/YYYY-MM-DD of rosdistro. The Ruby importer
    takes the first one the GitHub API lists, which needs every page of
    rosdistro's tags (GitHub allows 60 calls an hour without a login); git
    ls-remote lists them at once, without that limit. The API is the
    fallback without git."""
    try:
        out = subprocess.run(["git", "ls-remote", "--tags", "--refs", GIT_URL, f"refs/tags/{distro}/*"],
                             capture_output=True, text=True, timeout=300, check=True).stdout
    except (OSError, subprocess.SubprocessError) as e:
        message(f"git ls-remote {GIT_URL} failed ({e}), asking the GitHub API")
    else:
        tags = [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "\trefs/tags/" in line]
        if not tags:
            raise SystemExit(f"rosdep_import: ros/rosdistro has no tag {distro}/...: "
                             f"is {distro} a ROS distribution?")
        return max(tags)
    page = 1
    while True:
        try:
            tags = json.loads(fetch(TAGS_URL.format(page=page)))
        except urllib.error.HTTPError as e:
            raise SystemExit(f"rosdep_import: could not get the tags of ros/rosdistro from the "
                             f"GitHub API: {e} (use --tag {distro}/YYYY-MM-DD)")
        if not isinstance(tags, list):
            raise SystemExit(f"rosdep_import: could not get the tags of ros/rosdistro from the "
                             f"GitHub API: {tags}")
        for tag in tags:
            parts = tag["name"].split("/")
            if parts[0] == distro and len(parts) > 1:
                return distro + "/" + parts[1]
        if len(tags) < 100:
            raise SystemExit(f"rosdep_import: ros/rosdistro has no tag {distro}/...: "
                             f"is {distro} a ROS distribution?")
        page += 1


class Importer:
    def __init__(self, blacklist_file):
        with open(blacklist_file, encoding="utf-8") as f:
            self.blacklist = (yaml.load(f, Loader=Loader) or {}).get("blacklist") or []
        self.osdeps = ["#\n# This file is generated, do not edit!\n"]
        self.ros = ["#\n# This file is generated, do not edit!\n"]

    def pip_gem(self, entry):
        """check_pip_gem: a pip or gem entry is written as such."""
        for kind in ("pip", "gem"):
            if kind in entry:
                value = entry[kind]
                if isinstance(value, dict):
                    value = value["packages"]
                self.osdeps.append(f"    {kind}: {ruby_to_s(value)}\n")
                return True
        return False

    def rosdep_osdeps(self, url):
        data = yaml.load(fetch(url), Loader=Loader) or {}
        for name, osdep in data.items():
            if name in self.blacklist:
                continue
            ubuntu = osdep.get("ubuntu") if isinstance(osdep, dict) else None
            if isinstance(ubuntu, list):
                self.osdeps.append(f"{name}:\n    ubuntu: {ruby_to_s(ubuntu)}\n\n")
            elif isinstance(ubuntu, dict):
                self.osdeps.append(f"{name}:\n")
                if not self.pip_gem(ubuntu):
                    entry = "    ubuntu:\n"
                    is_pip = False
                    for os_version, deps in ubuntu.items():
                        os_version = "default" if os_version == "*" else str(os_version)
                        if deps is None:
                            entry += f"        {os_version}: nonexistent\n"
                        elif not self.pip_gem(deps):
                            entry += f"        {os_version}: {ruby_to_s(deps)}\n"
                        else:
                            is_pip = True
                    if not is_pip:
                        self.osdeps.append(entry)
                self.osdeps.append("\n")

    def ros_packages(self, distro):
        data = yaml.load(fetch(f"{RAW_URL}heads/master/{distro}/distribution.yaml"), Loader=Loader)
        for name, content in (data.get("repositories") or {}).items():
            release = content.get("release") if isinstance(content, dict) else None
            if isinstance(release, dict) and "packages" in release:
                packages = release["packages"]
            else:
                packages = [name]
            for package in packages:
                self.ros.append(f"{package}:\n    ubuntu: ros-{distro}-{package.replace('_', '-')}\n")

    def run(self, distro, tag=None):
        tag = tag or latest_tag(distro)
        message(f"Using tag: {tag} of https://github.com/ros/rosdistro to generate osdeps")
        self.osdeps.append(f"# based on https://github.com/ros/rosdistro tag {tag}\n#\n" + REFRESH)
        self.ros.append(f"# based on {RAW_URL}heads/master/{distro}/distribution.yaml\n#\n" + REFRESH)
        for name in ("base", "python", "ruby"):
            self.rosdep_osdeps(f"{RAW_URL}tags/{tag}/rosdep/{name}.yaml")
        self.ros_packages(distro)


def write(path, parts):
    """Replaced only once everything was downloaded (the Ruby importer
    truncated the files first, a failed import left them empty)."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="." + os.path.basename(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join(parts))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("distro", nargs="?", metavar="DISTRO",
                        default=os.environ.get("AUTOPROJ_CONFIG_ROS_DISTRO") or os.environ.get("ROS_DISTRO"),
                        help="the ROS distribution (default: ROS_DISTRO of the workspace or the environment)")
    parser.add_argument("--force", action="store_true",
                        default=os.environ.get("AUTOPROJ_CONFIG_ROS_OSDEP_FORCE_UPDATE") == "true",
                        help="import also when the files exist (ROS_OSDEP_FORCE_UPDATE)")
    parser.add_argument("--tag", help="the rosdistro tag of the rosdep files, e.g. jazzy/2026-10-05 "
                        "(default: the latest of the distribution)")
    parser.add_argument("--dir", default=PACKAGE_SET_DIR,
                        help="where the files are (default: the package set, %(default)s)")
    args = parser.parse_args(argv)
    if not args.distro:
        parser.error("no DISTRO given, and neither AUTOPROJ_CONFIG_ROS_DISTRO nor ROS_DISTRO is set")
    hook = os.environ.get("AUTOPROJ_HOOK") == "init"
    ubuntu = os.path.join(args.dir, "ubuntu.osdeps-" + args.distro)
    ros = os.path.join(args.dir, "ros.osdeps-" + args.distro)
    config = {}
    if args.force and hook:
        config["ROS_OSDEP_FORCE_UPDATE"] = False
    if args.force or not os.path.exists(ubuntu) or not os.path.exists(ros):
        message(f"Importing rosdep to {ubuntu} and {ros}")
        importer = Importer(os.path.join(args.dir, "rosdep.blacklist.yml"))
        try:
            importer.run(args.distro, args.tag)
        except (urllib.error.URLError, OSError) as e:
            raise SystemExit(f"rosdep_import: {e}")
        write(ubuntu, importer.osdeps)
        write(ros, importer.ros)
        config["IMPORTED_ROS_OSDEPS"] = args.distro
    if hook and config:
        sys.stdout.write(yaml.safe_dump({"config": config}, default_flow_style=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
