# Copyright 2022 - The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Utility functions that process cuttlefish images."""

import collections
import fnmatch
import glob
import json
import logging
import os
import posixpath as remote_path
import random
import re
import shlex
import subprocess
import tempfile
import time
import zipfile

from acloud import errors
from acloud.create import create_common
from acloud.internal import constants
from acloud.internal.lib import ota_tools
from acloud.internal.lib import ssh
from acloud.internal.lib import utils
from acloud.public import report


logger = logging.getLogger(__name__)

# Local build artifacts to be uploaded.
_ARTIFACT_FILES = ["*.img", "bootloader", "kernel"]
_SYSTEM_DLKM_IMAGE_NAMES = (
    "system_dlkm.flatten.ext4.img",  # GKI artifact
    "system_dlkm.img",  # cuttlefish artifact
)
_VENDOR_BOOT_IMAGE_NAME = "vendor_boot.img"
_KERNEL_IMAGE_NAMES = ("kernel", "bzImage", "Image")
_INITRAMFS_IMAGE_NAME = "initramfs.img"
_SUPER_IMAGE_NAME = "super.img"
_VENDOR_IMAGE_NAMES = ("vendor.img", "vendor_dlkm.img", "odm.img",
                       "odm_dlkm.img")
VendorImagePaths = collections.namedtuple(
    "VendorImagePaths",
    ["vendor", "vendor_dlkm", "odm", "odm_dlkm"])

# The relative path to the base directory containing cuttelfish runtime files.
# On a GCE instance, the directory is the SSH user's HOME.
GCE_BASE_DIR = "."
_REMOTE_HOST_BASE_DIR_FORMAT = "acloud_cf_%(num)d"
# By default, fetch_cvd or UploadArtifacts creates remote cuttlefish images and
# tools in the base directory. The user can set the image directory path by
# --remote-image-dir.
# The user may specify extra images such as --local-system-image and
# --local-kernel-image. UploadExtraImages uploads them to "acloud_image"
# subdirectory in the image directory. The following are the relative paths
# under the image directory.
_REMOTE_EXTRA_IMAGE_DIR = "acloud_image"
_REMOTE_BOOT_IMAGE_PATH = remote_path.join(_REMOTE_EXTRA_IMAGE_DIR, "boot.img")
_REMOTE_VENDOR_BOOT_IMAGE_PATH = remote_path.join(
    _REMOTE_EXTRA_IMAGE_DIR, _VENDOR_BOOT_IMAGE_NAME)
_REMOTE_VBMETA_IMAGE_PATH = remote_path.join(
    _REMOTE_EXTRA_IMAGE_DIR, "vbmeta.img")
_REMOTE_KERNEL_IMAGE_PATH = remote_path.join(
    _REMOTE_EXTRA_IMAGE_DIR, _KERNEL_IMAGE_NAMES[0])
_REMOTE_INITRAMFS_IMAGE_PATH = remote_path.join(
    _REMOTE_EXTRA_IMAGE_DIR, _INITRAMFS_IMAGE_NAME)
_REMOTE_SUPER_IMAGE_PATH = remote_path.join(
    _REMOTE_EXTRA_IMAGE_DIR, _SUPER_IMAGE_NAME)
# The symbolic link to --remote-image-dir. It's in the base directory.
_IMAGE_DIR_LINK_NAME = "image_dir_link"
# The text file contains the number of references to --remote-image-dir.
# Th path is --remote-image-dir + EXT.
_REF_CNT_FILE_EXT = ".lock"

# Remote host instance name
# hostname can be a domain name. "-" in hostname must be replaced with "_".
_REMOTE_HOST_INSTANCE_NAME_FORMAT = (
    constants.INSTANCE_TYPE_HOST +
    "-%(hostname)s-%(num)d-%(build_id)s-%(build_target)s")
_REMOTE_HOST_INSTANCE_NAME_PATTERN = re.compile(
    constants.INSTANCE_TYPE_HOST + r"-(?P<hostname>[\w.]+)-(?P<num>\d+)-.+")
# android-info.txt contents.
_CONFIG_PATTERN = re.compile(r"^config=(?P<config>.+)$", re.MULTILINE)
# launch_cvd arguments.
_DATA_POLICY_CREATE_IF_MISSING = "create_if_missing"
_DATA_POLICY_ALWAYS_CREATE = "always_create"
_NUM_AVDS_ARG = "-num_instances=%(num_AVD)s"
AGREEMENT_PROMPT_ARG = "-report_anonymous_usage_stats=y"
UNDEFOK_ARG = "-undefok=report_anonymous_usage_stats,config"
# Connect the OpenWrt device via console file.
_ENABLE_CONSOLE_ARG = "-console=true"
# WebRTC args
_WEBRTC_ID = "--webrtc_device_id=%(instance)s"
_WEBRTC_ARGS = ["--start_webrtc", "--vm_manager=crosvm"]
_VNC_ARGS = ["--start_vnc_server=true"]

# Cuttlefish runtime directory is specified by `-instance_dir <runtime_dir>`.
# Cuttlefish tools may create a symbolic link at the specified path.
# The actual location of the runtime directory depends on the version:
#
# In Android 10, the directory is `<runtime_dir>`.
#
# In Android 11 and 12, the directory is `<runtime_dir>.<num>`.
# `<runtime_dir>` is a symbolic link to the first device's directory.
#
# In the latest version, if `--instance-dir <runtime_dir>` is specified, the
# directory is `<runtime_dir>/instances/cvd-<num>`.
# `<runtime_dir>_runtime` and `<runtime_dir>.<num>` are symbolic links.
#
# If `--instance-dir <runtime_dir>` is not specified, the directory is
# `~/cuttlefish/instances/cvd-<num>`.
# `~/cuttlefish_runtime` and `~/cuttelfish_runtime.<num>` are symbolic links.
_LOCAL_LOG_DIR_FORMAT = os.path.join(
    "%(runtime_dir)s", "instances", "cvd-%(num)d", "logs")
# Relative paths in a base directory.
_REMOTE_RUNTIME_DIR_FORMAT = remote_path.join(
    "cuttlefish", "instances", "cvd-%(num)d")
_REMOTE_LEGACY_RUNTIME_DIR_FORMAT = "cuttlefish_runtime.%(num)d"
HOST_KERNEL_LOG = report.LogFile(
    "/var/log/kern.log", constants.LOG_TYPE_KERNEL_LOG, "host_kernel.log")

# Contents of the target_files archive.
_DOWNLOAD_MIX_IMAGE_NAME = "{build_target}-target_files-{build_id}.zip"
_TARGET_FILES_META_DIR_NAME = "META"
_TARGET_FILES_IMAGES_DIR_NAME = "IMAGES"
_MISC_INFO_FILE_NAME = "misc_info.txt"
# glob patterns of target_files entries used by acloud.
_TARGET_FILES_ENTRIES = [
    "IMAGES/" + pattern for pattern in _ARTIFACT_FILES
] + ["META/misc_info.txt"]

# Represents a 64-bit ARM architecture.
_ARM_MACHINE_TYPE = "aarch64"

# This arg won't be passed to `cvd create` or `launch_cvd` command.
# Used only by acloud to determine whether to use `cvd create` or `launch_cvd`.
_LAUNCH_ARG_USE_LAUNCH_CVD="-acloud_only_use_launch_cvd"

# Replaces `bin/powerwash_cvd` for Tradefed client when
# instance is created via `cvd create`
_CVD_POWERWASH_SCRIPT = """#!/bin/bash
set -e -x
cvd powerwash
"""

def GetAdbPorts(base_instance_num, num_avds_per_instance):
    """Get ADB ports of cuttlefish.

    Args:
        base_instance_num: An integer or None, the instance number of the first
                           device.
        num_avds_per_instance: An integer or None, the number of devices.

    Returns:
        The port numbers as a list of integers.
    """
    return [constants.CF_ADB_PORT + (base_instance_num or 1) - 1 + index
            for index in range(num_avds_per_instance or 1)]


def GetVncPorts(base_instance_num, num_avds_per_instance):
    """Get VNC ports of cuttlefish.

    Args:
        base_instance_num: An integer or None, the instance number of the first
                           device.
        num_avds_per_instance: An integer or None, the number of devices.

    Returns:
        The port numbers as a list of integers.
    """
    return [constants.CF_VNC_PORT + (base_instance_num or 1) - 1 + index
            for index in range(num_avds_per_instance or 1)]


@utils.TimeExecute(function_description="Extracting target_files zip.")
def ExtractTargetFilesZip(zip_path, output_dir):
    """Extract images and misc_info.txt from a target_files zip."""
    with zipfile.ZipFile(zip_path, "r") as zip_file:
        for entry in zip_file.namelist():
            if any(fnmatch.fnmatch(entry, pattern) for pattern in
                   _TARGET_FILES_ENTRIES):
                zip_file.extract(entry, output_dir)


def _UploadImageZip(ssh_obj, remote_image_dir, image_zip):
    """Upload an image zip to a remote host and a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        image_zip: The path to the image zip.
    """
    remote_cmd = f"/usr/bin/install_zip.sh {remote_image_dir} < {image_zip}"
    logger.debug("remote_cmd:\n %s", remote_cmd)
    ssh_obj.Run(remote_cmd)


def _UploadImageDir(ssh_obj, remote_image_dir, image_dir):
    """Upload an image directory to a remote host or a GCE instance.

    The images are compressed for faster upload.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        image_dir: The directory containing the files to be uploaded.
    """
    try:
        images_path = os.path.join(image_dir, "required_images")
        with open(images_path, "r", encoding="utf-8") as images:
            artifact_files = images.read().splitlines()
    except IOError:
        # Older builds may not have a required_images file. In this case
        # we fall back to *.img.
        artifact_files = []
        for file_name in _ARTIFACT_FILES:
            artifact_files.extend(
                os.path.basename(image) for image in glob.glob(
                    os.path.join(image_dir, file_name)))
    # Upload android-info.txt to parse config value.
    artifact_files.append(constants.ANDROID_INFO_FILE)
    cmd = (f"tar -cf - --lzop -S -C {image_dir} {' '.join(artifact_files)} | "
           f"{ssh_obj.GetBaseCmd(constants.SSH_BIN)} -- "
           f"tar -xf - --lzop -S -C {remote_image_dir}")
    logger.debug("cmd:\n %s", cmd)
    ssh.ShellCmdWithRetry(cmd)


def _UploadCvdHostPackage(ssh_obj, remote_image_dir, cvd_host_package):
    """Upload a CVD host package to a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote base directory.
        cvd_host_package: The path to the CVD host package.
    """
    if os.path.isdir(cvd_host_package):
        cmd = (f"tar -cf - --lzop -S -C {cvd_host_package} . | "
               f"{ssh_obj.GetBaseCmd(constants.SSH_BIN)} -- "
               f"tar -xf - --lzop -S -C {remote_image_dir}")
        logger.debug("cmd:\n %s", cmd)
        ssh.ShellCmdWithRetry(cmd)
    else:
        remote_cmd = f"tar -xzf - -C {remote_image_dir} < {cvd_host_package}"
        logger.debug("remote_cmd:\n %s", remote_cmd)
        ssh_obj.Run(remote_cmd)


@utils.TimeExecute(function_description="Processing and uploading local images")
def UploadArtifacts(ssh_obj, remote_image_dir, image_path, cvd_host_package):
    """Upload images and a CVD host package to a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        image_path: A string, the path to the image zip built by `m dist`,
                    the directory containing the images built by `m`, or
                    the directory containing extracted target files.
        cvd_host_package: A string, the path to the CVD host package in gzip.
    """
    if os.path.isdir(image_path):
        _UploadImageDir(ssh_obj, remote_image_dir, FindImageDir(image_path))
    else:
        _UploadImageZip(ssh_obj, remote_image_dir, image_path)
    if cvd_host_package:
        _UploadCvdHostPackage(ssh_obj, remote_image_dir, cvd_host_package)


def FindBootImages(search_path):
    """Find boot and vendor_boot images in a path.

    Args:
        search_path: A path to an image file or an image directory.

    Returns:
        The boot image path and the vendor_boot image path. Each value can be
        None if the path doesn't exist.

    Raises:
        errors.GetLocalImageError if search_path contains more than one boot
        image or the file format is not correct.
    """
    boot_image_path = create_common.FindBootImage(search_path,
                                                  raise_error=False)
    vendor_boot_image_path = os.path.join(search_path, _VENDOR_BOOT_IMAGE_NAME)
    if not os.path.isfile(vendor_boot_image_path):
        vendor_boot_image_path = None

    return boot_image_path, vendor_boot_image_path


def FindKernelImages(search_path):
    """Find kernel and initramfs images in a path.

    Args:
        search_path: A path to an image directory.

    Returns:
        The kernel image path and the initramfs image path. Each value can be
        None if the path doesn't exist.
    """
    paths = [os.path.join(search_path, name) for name in _KERNEL_IMAGE_NAMES]
    kernel_image_path = next((path for path in paths if os.path.isfile(path)),
                             None)

    initramfs_image_path = os.path.join(search_path, _INITRAMFS_IMAGE_NAME)
    if not os.path.isfile(initramfs_image_path):
        initramfs_image_path = None

    return kernel_image_path, initramfs_image_path


@utils.TimeExecute(function_description="Uploading local kernel images.")
def _UploadKernelImages(ssh_obj, remote_image_dir, kernel_search_path,
                        vendor_boot_search_path):
    """Find and upload kernel or boot images to a remote host or a GCE
    instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        kernel_search_path: A path to an image file or an image directory.
        vendor_boot_search_path: A path to a vendor boot image file or an image
                                 directory.

    Returns:
        A list of string pairs. Each pair consists of a launch_cvd option and a
        remote path.

    Raises:
        errors.GetLocalImageError if search_path does not contain kernel
        images.
    """
    # Assume that the caller cleaned up the remote home directory.
    ssh_obj.Run("mkdir -p " +
                remote_path.join(remote_image_dir, _REMOTE_EXTRA_IMAGE_DIR))

    # Find images
    kernel_image_path = None
    initramfs_image_path = None
    boot_image_path = None
    vendor_boot_image_path = None

    if kernel_search_path:
        kernel_image_path, initramfs_image_path = FindKernelImages(
            kernel_search_path)
        if not (kernel_image_path and initramfs_image_path):
            boot_image_path, vendor_boot_image_path = FindBootImages(
                kernel_search_path)

    if vendor_boot_search_path:
        vendor_boot_image_path = create_common.FindVendorBootImage(
            vendor_boot_search_path)

    # Upload
    launch_cvd_args = []

    if kernel_image_path and initramfs_image_path:
        remote_kernel_image_path = remote_path.join(
            remote_image_dir, _REMOTE_KERNEL_IMAGE_PATH)
        remote_initramfs_image_path = remote_path.join(
            remote_image_dir, _REMOTE_INITRAMFS_IMAGE_PATH)
        ssh_obj.ScpPushFile(kernel_image_path, remote_kernel_image_path)
        ssh_obj.ScpPushFile(initramfs_image_path, remote_initramfs_image_path)
        launch_cvd_args.append(("-kernel_path", remote_kernel_image_path))
        launch_cvd_args.append(("-initramfs_path", remote_initramfs_image_path))

    if boot_image_path:
        remote_boot_image_path = remote_path.join(
            remote_image_dir, _REMOTE_BOOT_IMAGE_PATH)
        ssh_obj.ScpPushFile(boot_image_path, remote_boot_image_path)
        launch_cvd_args.append(("-boot_image", remote_boot_image_path))

    if vendor_boot_image_path:
        remote_vendor_boot_image_path = remote_path.join(
            remote_image_dir, _REMOTE_VENDOR_BOOT_IMAGE_PATH)
        ssh_obj.ScpPushFile(vendor_boot_image_path,
                            remote_vendor_boot_image_path)
        launch_cvd_args.append(
            ("-vendor_boot_image", remote_vendor_boot_image_path))

    if not launch_cvd_args:
        raise errors.GetLocalImageError(
            f"{kernel_search_path}, {vendor_boot_search_path} is not a boot "
            "image or a directory containing images.")

    return launch_cvd_args


def _FindSystemDlkmImage(search_path):
    """Find system_dlkm image in a path.

    Args:
        search_path: A path to an image file or an image directory.

    Returns:
        The system_dlkm image path.

    Raises:
        errors.GetLocalImageError if search_path does not contain a
        system_dlkm image.
    """
    if os.path.isfile(search_path):
        return search_path

    for name in _SYSTEM_DLKM_IMAGE_NAMES:
        path = os.path.join(search_path, name)
        if os.path.isfile(path):
            return path

    raise errors.GetLocalImageError(
        f"{search_path} is not a system_dlkm image or a directory containing "
        "images.")


def _MixSuperImage(super_image_path, avd_spec, target_files_dir, ota):
    """Mix super image from device images and extra images.

    Args:
        super_image_path: The path to the output mixed super image.
        avd_spec: An AvdSpec object.
        target_files_dir: The path to the extracted target_files zip containing
                          device images and misc_info.txt.
        ota: An OtaTools object.
    """
    misc_info_path = FindMiscInfo(target_files_dir)
    image_dir = FindImageDir(target_files_dir)

    system_image_path = None
    system_ext_image_path = None
    product_image_path = None
    system_dlkm_image_path = None
    vendor_image_path = None
    vendor_dlkm_image_path = None
    odm_image_path = None
    odm_dlkm_image_path = None

    if avd_spec.local_system_image:
        (
            system_image_path,
            system_ext_image_path,
            product_image_path,
        ) = create_common.FindSystemImages(avd_spec.local_system_image)

    if avd_spec.local_system_dlkm_image:
        system_dlkm_image_path = _FindSystemDlkmImage(
            avd_spec.local_system_dlkm_image)

    if avd_spec.local_vendor_image:
        (
            vendor_image_path,
            vendor_dlkm_image_path,
            odm_image_path,
            odm_dlkm_image_path,
        ) = FindVendorImages(avd_spec.local_vendor_image)

    ota.MixSuperImage(super_image_path, misc_info_path, image_dir,
                      system_image=system_image_path,
                      system_ext_image=system_ext_image_path,
                      product_image=product_image_path,
                      system_dlkm_image=system_dlkm_image_path,
                      vendor_image=vendor_image_path,
                      vendor_dlkm_image=vendor_dlkm_image_path,
                      odm_image=odm_image_path,
                      odm_dlkm_image=odm_dlkm_image_path)


@utils.TimeExecute(function_description="Uploading disabled vbmeta image.")
def _UploadVbmetaImage(ssh_obj, remote_image_dir, vbmeta_image_path):
    """Upload disabled vbmeta image to a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        vbmeta_image_path: The path to the vbmeta image.

    Returns:
        A pair of strings, the launch_cvd option and the remote path.
    """
    remote_vbmeta_image_path = remote_path.join(remote_image_dir,
                                                _REMOTE_VBMETA_IMAGE_PATH)
    ssh_obj.ScpPushFile(vbmeta_image_path, remote_vbmeta_image_path)
    return "-vbmeta_image", remote_vbmeta_image_path


def AreTargetFilesRequired(avd_spec):
    """Return whether UploadExtraImages requires target_files_dir."""
    return bool(avd_spec.local_system_image or avd_spec.local_vendor_image or
                avd_spec.local_system_dlkm_image)


def UploadExtraImages(ssh_obj, remote_image_dir, avd_spec, target_files_dir):
    """Find and upload the images specified in avd_spec.

    This function finds the kernel, system, and vendor images specified in
    avd_spec. It processes them and uploads kernel, super, and vbmeta images.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        avd_spec: An AvdSpec object containing extra image paths.
        target_files_dir: The path to an extracted target_files zip if the
                          avd_spec requires building a super image.

    Returns:
        A list of string pairs. Each pair consists of a launch_cvd option and a
        remote path.

    Raises:
        errors.GetLocalImageError if any specified image path does not exist.
        errors.CheckPathError if avd_spec.local_tool_dirs do not contain OTA
        tools, or target_files_dir does not contain misc_info.txt.
        ValueError if target_files_dir is required but not specified.
    """
    extra_img_args = []
    if avd_spec.local_kernel_image or avd_spec.local_vendor_boot_image:
        extra_img_args += _UploadKernelImages(ssh_obj, remote_image_dir,
                                              avd_spec.local_kernel_image,
                                              avd_spec.local_vendor_boot_image)


    if AreTargetFilesRequired(avd_spec):
        if not target_files_dir:
            raise ValueError("target_files_dir is required when avd_spec has "
                             "local system image, local system_dlkm image, or "
                             "local vendor image.")
        ota = ota_tools.FindOtaTools(
            avd_spec.local_tool_dirs + create_common.GetNonEmptyEnvVars(
                constants.ENV_ANDROID_SOONG_HOST_OUT,
                constants.ENV_ANDROID_HOST_OUT))
        ssh_obj.Run(
            "mkdir -p " +
            remote_path.join(remote_image_dir, _REMOTE_EXTRA_IMAGE_DIR))
        with tempfile.TemporaryDirectory() as super_image_dir:
            _MixSuperImage(os.path.join(super_image_dir, _SUPER_IMAGE_NAME),
                           avd_spec, target_files_dir, ota)
            extra_img_args.append(_UploadSuperImage(ssh_obj, remote_image_dir,
                                                    super_image_dir))

            vbmeta_image_path = os.path.join(super_image_dir, "vbmeta.img")
            ota.MakeDisabledVbmetaImage(vbmeta_image_path)
            extra_img_args.append(_UploadVbmetaImage(ssh_obj, remote_image_dir,
                                                     vbmeta_image_path))

    return extra_img_args


@utils.TimeExecute(function_description="Uploading super image.")
def _UploadSuperImage(ssh_obj, remote_image_dir, super_image_dir):
    """Upload a super image to a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.
        super_image_dir: The path to the directory containing the super image.

    Returns:
        A pair of strings, the launch_cvd option and the remote path.
    """
    remote_super_image_path = remote_path.join(remote_image_dir,
                                               _REMOTE_SUPER_IMAGE_PATH)
    remote_super_image_dir = remote_path.dirname(remote_super_image_path)
    cmd = (f"tar -cf - --lzop -S -C {super_image_dir} {_SUPER_IMAGE_NAME} | "
           f"{ssh_obj.GetBaseCmd(constants.SSH_BIN)} -- "
           f"tar -xf - --lzop -S -C {remote_super_image_dir}")
    ssh.ShellCmdWithRetry(cmd)
    return "-super_image", remote_super_image_path


def CleanUpRemoteCvd(ssh_obj, remote_dir, raise_error):
    """Call stop_cvd and delete the files on a remote host.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The remote base directory.
        raise_error: Whether to raise an error if the remote instance is not
                     running.

    Raises:
        subprocess.CalledProcessError if any command fails.
    """
    # FIXME: Use the images and launch_cvd in --remote-image-dir when
    # cuttlefish can reliably share images.
    _DeleteRemoteImageDirLink(ssh_obj, remote_dir)
    home = remote_path.join("$HOME", remote_dir)
    stop_cvd_path = remote_path.join(remote_dir, "bin", "stop_cvd")
    stop_cvd_cmd = f"'HOME={home} {constants.ENV_CVD_INVOKER}={constants.CVD_INVOKER_ACLOUD} {stop_cvd_path}'"
    if raise_error:
        ssh_obj.Run(stop_cvd_cmd)
    else:
        try:
            ssh_obj.Run(stop_cvd_cmd, retry=0)
        except Exception as e:
            logger.debug(
                "Failed to stop_cvd (possibly no running device): %s", e)

    # This command deletes all files except hidden files under remote_dir.
    # It does not raise an error if no files can be deleted.
    ssh_obj.Run(f"'rm -rf {remote_path.join(remote_dir, '*')}'")


def GetRemoteHostBaseDir(base_instance_num):
    """Get remote base directory by instance number.

    Args:
        base_instance_num: Integer or None, the instance number of the device.

    Returns:
        The remote base directory.
    """
    return _REMOTE_HOST_BASE_DIR_FORMAT % {"num": base_instance_num or 1}


def FormatRemoteHostInstanceName(hostname, base_instance_num, build_id,
                                 build_target):
    """Convert a hostname and build info to an instance name.

    Args:
        hostname: String, the IPv4 address or domain name of the remote host.
        base_instance_num: Integer or None, the instance number of the device.
        build_id: String, the build id.
        build_target: String, the build target, e.g., aosp_cf_x86_64_phone.

    Return:
        String, the instance name.
    """
    return _REMOTE_HOST_INSTANCE_NAME_FORMAT % {
        "hostname": hostname.replace("-", "_"),
        "num": base_instance_num or 1,
        "build_id": build_id,
        "build_target": build_target}


def ParseRemoteHostAddress(instance_name):
    """Parse hostname from a remote host instance name.

    Args:
        instance_name: String, the instance name.

    Returns:
        The hostname and the base directory as strings.
        None if the name does not represent a remote host instance.
    """
    match = _REMOTE_HOST_INSTANCE_NAME_PATTERN.fullmatch(instance_name)
    if match:
        return (match.group("hostname").replace("_", "-"),
                GetRemoteHostBaseDir(int(match.group("num"))))
    return None


def PrepareRemoteImageDirLink(ssh_obj, remote_dir, remote_image_dir):
    """Create a link to a directory containing images and tools.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The directory in which the link is created.
        remote_image_dir: The directory that is linked to.
    """
    remote_link = remote_path.join(remote_dir, _IMAGE_DIR_LINK_NAME)

    # If remote_image_dir is relative to HOME, compute the relative path based
    # on remote_dir.
    ln_cmd = ("ln -s " +
              ("" if remote_path.isabs(remote_image_dir) else "-r ") +
              f"{remote_image_dir} {remote_link}")

    remote_ref_cnt = remote_path.normpath(remote_image_dir) + _REF_CNT_FILE_EXT
    ref_cnt_cmd = (f"expr $(test -s {remote_ref_cnt} && "
                   f"cat {remote_ref_cnt} || echo 0) + 1 > {remote_ref_cnt}")

    # `flock` creates the file automatically.
    # This command should create its parent directory before `flock`.
    ssh_obj.Run(shlex.quote(
        f"mkdir -p {remote_image_dir} && flock {remote_ref_cnt} -c " +
        shlex.quote(
            f"mkdir -p {remote_dir} {remote_image_dir} && "
            f"{ln_cmd} && {ref_cnt_cmd}")))


def _DeleteRemoteImageDirLink(ssh_obj, remote_dir):
    """Delete the directories containing images and tools.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The directory containing the link to the image directory.
    """
    remote_link = remote_path.join(remote_dir, _IMAGE_DIR_LINK_NAME)
    # This command returns an absolute path if the link exists; otherwise
    # an empty string. It raises an exception only if connection error.
    remote_image_dir = ssh_obj.Run(
        shlex.quote(f"readlink -n -e {remote_link} || true"))
    if not remote_image_dir:
        return

    remote_ref_cnt = (remote_path.normpath(remote_image_dir) +
                      _REF_CNT_FILE_EXT)
    # `expr` returns 1 if the result is 0.
    ref_cnt_cmd = (f"expr $(test -s {remote_ref_cnt} && "
                   f"cat {remote_ref_cnt} || echo 1) - 1 > "
                   f"{remote_ref_cnt}")

    # `flock` creates the file automatically.
    # This command should create its parent directory before `flock`.
    ssh_obj.Run(shlex.quote(
        f"mkdir -p {remote_image_dir} && flock {remote_ref_cnt} -c " +
        shlex.quote(
            f"rm -f {remote_link} && "
            f"{ref_cnt_cmd} || "
            f"rm -rf {remote_image_dir} {remote_ref_cnt}")))


def LoadRemoteImageArgs(ssh_obj, remote_timestamp_path, remote_args_path,
                        deadline):
    """Load launch_cvd arguments from a remote path.

    Acloud processes using the same --remote-image-dir synchronizes on
    remote_timestamp_path and remote_args_path in the directory. This function
    implements the synchronization in 3 steps:

    1. This function checks whether remote_timestamp_path is empty. If it is,
    this acloud process becomes the uploader. This function writes the upload
    deadline to the file and returns None. The caller should upload files to
    the --remote-image-dir and then call SaveRemoteImageArgs. The upload
    deadline written to the file represents when this acloud process should
    complete uploading.

    2. If remote_timestamp_path is not empty, this function reads the upload
    deadline from it. It then waits until remote_args_path contains the
    arguments in a valid format, or the upload deadline passes.

    3. If this function loads arguments from remote_args_path successfully,
    it returns the arguments. Otherwise, the uploader misses the deadline. The
    --remote-image-dir is not usable. This function raises an error. It does
    not attempt to reset the --remote-image-dir.

    Args:
        ssh_obj: An Ssh object.
        remote_timestamp_path: The remote path containing the time when the
                               uploader will complete.
        remote_args_path: The remote path where the arguments are loaded.
        deadline: The deadline written to remote_timestamp_path if this process
                  becomes the uploader.

    Returns:
        A list of string pairs, the arguments generated by UploadExtraImages.
        None if the directory has not been initialized.

    Raises:
        errors.CreateError if timeout.
    """
    timeout = int(deadline - time.time())
    if timeout <= 0:
        raise errors.CreateError("Timed out before loading remote image args.")

    timestamp_cmd = (f"test -s {remote_timestamp_path} && "
                     f"cat {remote_timestamp_path} || "
                     f"expr $(date +%s) + {timeout} > {remote_timestamp_path}")
    upload_deadline = ssh_obj.Run(shlex.quote(
        f"flock {remote_timestamp_path} -c " +
        shlex.quote(timestamp_cmd))).strip()
    if not upload_deadline:
        return None

    # Wait until remote_args_path is not empty or upload_deadline <= now.
    wait_cmd = (f"test -s {remote_args_path} -o "
                f"{upload_deadline} -le $(date +%s) || echo wait...")
    timeout = deadline - time.time()
    utils.PollAndWait(
        lambda : ssh_obj.Run(shlex.quote(
            f"flock {remote_args_path} -c " + shlex.quote(wait_cmd))),
        expected_return="",
        timeout_exception=errors.CreateError(
            f"{remote_args_path} is not ready within {timeout} secs"),
        timeout_secs=timeout,
        sleep_interval_secs=10 + random.uniform(0, 5))

    args_str = ssh_obj.Run(shlex.quote(
        f"flock {remote_args_path} -c " +
        shlex.quote(f"cat {remote_args_path}")))
    if not args_str:
        raise errors.CreateError(
            f"The uploader did not meet the deadline {upload_deadline}. "
            f"{remote_args_path} is unusable.")
    try:
        return json.loads(args_str)
    except json.JSONDecodeError as e:
        raise errors.CreateError(f"Cannot load {remote_args_path}: {e}")


def SaveRemoteImageArgs(ssh_obj, remote_args_path, launch_cvd_args):
    """Save launch_cvd arguments to a remote path.

    Args:
        ssh_obj: An Ssh object.
        remote_args_path: The remote path where the arguments are saved.
        launch_cvd_args: A list of string pairs, the arguments generated by
                         UploadExtraImages.
    """
    # args_str is interpreted three times by SSH, remote shell, and flock.
    args_str = shlex.quote(json.dumps(launch_cvd_args))
    ssh_obj.Run(shlex.quote(
        f"flock {remote_args_path} -c " +
        shlex.quote(f"echo {args_str} > {remote_args_path}")))


def GetConfigFromRemoteAndroidInfo(ssh_obj, remote_image_dir):
    """Get config from android-info.txt on a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_image_dir: The remote image directory.

    Returns:
        A string, the config value. For example, "phone".
    """
    android_info = ssh_obj.GetCmdOutput(
        "cat " +
        remote_path.join(remote_image_dir, constants.ANDROID_INFO_FILE))
    logger.debug("Android info: %s", android_info)
    config_match = _CONFIG_PATTERN.search(android_info)
    if config_match:
        return config_match.group("config")
    return None


# pylint:disable=too-many-branches
def _GetLaunchCvdArgs(avd_spec, config):
    """Get launch_cvd arguments for remote instances.

    Args:
        avd_spec: An AVDSpec instance.
        config: A string or None, the name of the predefined hardware config.
                e.g., "auto", "phone", and "tv".

    Returns:
        A list of strings, arguments of launch_cvd.
    """
    launch_cvd_args = []

    blank_data_disk_size_gb = avd_spec.cfg.extra_data_disk_size_gb
    if blank_data_disk_size_gb and blank_data_disk_size_gb > 0:
        launch_cvd_args.append(
            "-data_policy=" + _DATA_POLICY_CREATE_IF_MISSING)
        launch_cvd_args.append(
            "-blank_data_image_mb=" + str(blank_data_disk_size_gb * 1024))

    if config:
        launch_cvd_args.append("-config=" + config)
    if avd_spec.hw_customize or not config:
        launch_cvd_args.append(
            "-x_res=" + avd_spec.hw_property[constants.HW_X_RES])
        launch_cvd_args.append(
            "-y_res=" + avd_spec.hw_property[constants.HW_Y_RES])
        launch_cvd_args.append(
            "-dpi=" + avd_spec.hw_property[constants.HW_ALIAS_DPI])
        if constants.HW_ALIAS_DISK in avd_spec.hw_property:
            launch_cvd_args.append(
                "-data_policy=" + _DATA_POLICY_ALWAYS_CREATE)
            launch_cvd_args.append(
                "-blank_data_image_mb="
                + avd_spec.hw_property[constants.HW_ALIAS_DISK])
        if constants.HW_ALIAS_CPUS in avd_spec.hw_property:
            launch_cvd_args.append(
                "-cpus=" + str(avd_spec.hw_property[constants.HW_ALIAS_CPUS]))
        if constants.HW_ALIAS_MEMORY in avd_spec.hw_property:
            launch_cvd_args.append(
                "-memory_mb=" +
                str(avd_spec.hw_property[constants.HW_ALIAS_MEMORY]))

    if avd_spec.connect_webrtc:
        launch_cvd_args.extend(_WEBRTC_ARGS)
        if avd_spec.webrtc_device_id:
            launch_cvd_args.append(
                _WEBRTC_ID % {"instance": avd_spec.webrtc_device_id})
    if avd_spec.connect_vnc:
        launch_cvd_args.extend(_VNC_ARGS)
    if avd_spec.openwrt:
        launch_cvd_args.append(_ENABLE_CONSOLE_ARG)
    if avd_spec.num_avds_per_instance > 1:
        launch_cvd_args.append(
            _NUM_AVDS_ARG % {"num_AVD": avd_spec.num_avds_per_instance})
    if avd_spec.base_instance_num:
        launch_cvd_args.append(
            "--base_instance_num=" + str(avd_spec.base_instance_num))
    if avd_spec.launch_args:
        # b/286321583: Need to process \" as ".
        launch_cvd_args.append(avd_spec.launch_args.replace("\\\"", "\""))

    launch_cvd_args.append(UNDEFOK_ARG)
    launch_cvd_args.append(AGREEMENT_PROMPT_ARG)
    return launch_cvd_args


def GetRemoteLaunchCvdCmd(remote_dir, avd_spec, config, extra_args):
    """Get launch_cvd command for remote instances.

    Args:
        remote_dir: The remote base directory.
        avd_spec: An AVDSpec instance.
        config: A string or None, the name of the predefined hardware config.
                e.g., "auto", "phone", and "tv".
        extra_args: Collection of strings, the extra arguments.

    Returns:
        A string, the launch_cvd command.
    """
    for attr in dir(avd_spec):
        logger.debug(f"avd_spec.{attr} = %r", getattr(avd_spec, attr))
    launch_cvd_args = _GetLaunchCvdArgs(avd_spec, config)
    logger.debug("launch_cvd_args: %s", launch_cvd_args)
    use_cvd_create = True
    for i, arg in enumerate(launch_cvd_args):
        if _LAUNCH_ARG_USE_LAUNCH_CVD in arg:
            use_cvd_create = False
            logger.debug("launch cvd arg: %s, removing %s", arg, _LAUNCH_ARG_USE_LAUNCH_CVD)
            arg = arg.replace(_LAUNCH_ARG_USE_LAUNCH_CVD, "")
            launch_cvd_args[i] = arg
    cmd = [
        "HOME=" + remote_path.join("$HOME", remote_dir),
        f"{constants.ENV_CVD_INVOKER}={constants.CVD_INVOKER_ACLOUD}",
    ]
    if use_cvd_create:
        cmd.extend([constants.CMD_CVD, "create"])
    else:
        cmd.extend([remote_path.join(remote_dir, "bin", "launch_cvd"), "-daemon"])
    logger.debug("extra_args: %s", extra_args)
    cmd.extend(extra_args)
    cmd.extend(launch_cvd_args)
    logger.debug("cmd: %s", cmd)
    return " ".join(cmd)

def _SymlinkDirsForCvdCreate(ssh_obj):
    """symlink directories when using cvd create.

    When Tradefed uses `acloud` it expects instance
    runtime directory at:

    $HOME/cuttlefish/instances/cvd-1

    When `acloud` uses `cvd create` rather `launch_cvd`
    that directory does not exist.

    Args:
        ssh_obj: An Ssh object.
    """
    try:
        cvd_version = ssh_obj.Run(
            f"'{constants.ENV_CVD_INVOKER}={constants.CVD_INVOKER_ACLOUD} {constants.CMD_CVD} version'",
            30,
            retry=0,
        )
        logger.debug("cvd version: %s", cvd_version)
        # cvd fleet output example
        # {
        #   "groups": [
        #     {
        #       "group_name": "cvd_1",
        #       "instances": [
        #         {
        #           "adb_port": 6520,
        #           "adb_serial": "0.0.0.0:6520",
        #           "assembly_dir": "/tmp/cvd/1001/178059/home/cuttlefish/assembly",
        #           "displays": [
        #             "720 x 1280 ( 320 )"
        #           ],
        #           "instance_dir": "/tmp/cvd/1001/178059/home/cuttlefish/instances/cvd-1",
        #           "instance_name": "1",
        #           "status": "Running",
        #           "web_access": "https://localhost:1443/devices/cvd_1-1-1/files/client.html",
        #           "webrtc_device_id": "cvd_1-1-1",
        #           "webrtc_port": "8443"
        #         }
        #       ],
        #       "start_time": "2025-10-03 19:43:28"
        #     }
        #   ]
        # }
        cmd = (
            f"{constants.ENV_CVD_INVOKER}={constants.CVD_INVOKER_ACLOUD}"
            f" {constants.CMD_CVD} fleet 2>/dev/null"
        )
        cvd_fleet_str = ssh_obj.Run(f"'{cmd}'", 30, retry=0)
        logger.debug("cvd fleet output:\n\n%s\n\n", cvd_fleet_str)
        cvd_fleet = json.loads(cvd_fleet_str)
        groups = cvd_fleet.get("groups", [])
        if len(groups) != 1:
            return
        group = groups[0]
        instances = group.get("instances", [])
        if len(instances) != 1:
            return
        instance = instances[0]
        logger.debug("instance: %s", instance)
        instance_dir = instance.get("instance_dir", "")
        if instance_dir == "":
            return
        cmd = "mkdir -p $HOME/cuttlefish/instances"
        ssh_obj.Run(f"'{cmd}'", 30, retry=0)
        cmd = f"ln -s {instance_dir} $HOME/cuttlefish/instances/cvd-1"
        ssh_obj.Run(f"'{cmd}'", 30, retry=0)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        utils.PrintColorString(str(e), utils.TextColors.FAIL)

def _HandleTFPowerwashForCvdCreate(ssh_obj):
    """handle powerwash for TF client when using `cvd create`.

    Tradefed uses hardcoded path `bin/powerwash_cvd` for
    powerwashing. When the device is created via
    `cvd create` calling powerwash this way fails.

    Args:
        ssh_obj: An Ssh object.
    """
    try:
        ssh_obj.Run("'rm bin/powerwash_cvd'")
        ssh_obj.Run(f"'echo \"{_CVD_POWERWASH_SCRIPT}\" > bin/powerwash_cvd'")
        ssh_obj.Run("cat bin/powerwash_cvd")
        ssh_obj.Run("chmod +x bin/powerwash_cvd")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        utils.PrintColorString(str(e), utils.TextColors.FAIL)

def ExecuteRemoteLaunchCvd(ssh_obj, cmd, boot_timeout_secs):
    """launch_cvd command on a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        cmd: A string generated by GetRemoteLaunchCvdCmd.
        boot_timeout_secs: A float, the timeout for the command.

    Returns:
        The error message as a string if the command fails.
        An empty string if the command succeeds.
    """
    try:
        ssh_obj.Run(f"-t '{cmd}'", boot_timeout_secs, retry=0)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            errors.DeviceConnectionError, errors.LaunchCVDFail) as e:
        error_msg = "Device did not boot"
        if isinstance(e, subprocess.TimeoutExpired):
            error_msg = ("Device did not finish on boot within "
                         f"{boot_timeout_secs} secs)")
        if constants.ERROR_MSG_VNC_NOT_SUPPORT in str(e):
            error_msg = ("VNC is not supported in the current build. Please "
                         "try WebRTC such as '$acloud create' or "
                         "'$acloud create --autoconnect webrtc'")
        if constants.ERROR_MSG_WEBRTC_NOT_SUPPORT in str(e):
            error_msg = ("WEBRTC is not supported in the current build. "
                         "Please try VNC such as "
                         "'$acloud create --autoconnect vnc'")
        utils.PrintColorString(str(e), utils.TextColors.FAIL)
        return error_msg
    finally:
        if "cvd create" in cmd:
            logger.debug("used `cvd create`: symlink dirs")
            _SymlinkDirsForCvdCreate(ssh_obj)
            _HandleTFPowerwashForCvdCreate(ssh_obj)
    return ""


def _GetRemoteRuntimeDirs(ssh_obj, remote_dir, base_instance_num,
                          num_avds_per_instance):
    """Get cuttlefish runtime directories on a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The remote base directory.
        base_instance_num: An integer, the instance number of the first device.
        num_avds_per_instance: An integer, the number of devices.

    Returns:
        A list of strings, the paths to the runtime directories.
    """
    runtime_dir = remote_path.join(
        remote_dir, _REMOTE_RUNTIME_DIR_FORMAT % {"num": base_instance_num})
    try:
        ssh_obj.Run(f"test -d {runtime_dir}", retry=0)
        return [remote_path.join(remote_dir,
                                 _REMOTE_RUNTIME_DIR_FORMAT %
                                 {"num": base_instance_num + num})
                for num in range(num_avds_per_instance)]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        logger.debug("%s is not the runtime directory.", runtime_dir)

    legacy_runtime_dirs = [
        remote_path.join(remote_dir, constants.REMOTE_LOG_FOLDER)]
    legacy_runtime_dirs.extend(
        remote_path.join(remote_dir,
                         _REMOTE_LEGACY_RUNTIME_DIR_FORMAT %
                         {"num": base_instance_num + num})
        for num in range(1, num_avds_per_instance))
    return legacy_runtime_dirs

def GetRemoteFetchLog(remote_image_dir):
    """Get the fetch.log created by fetch_cvd on a remote host or a GCE instance.

    Args:
        remote_image_dir: The remote image directory.

    Returns:
        An object of report.LogFile.
    """
    return report.LogFile(
        remote_path.join(remote_image_dir, "fetch.log"),
        constants.LOG_TYPE_CUTTLEFISH_LOG)


def GetRemoteFetcherConfigJson(remote_image_dir):
    """Get the config created by fetch_cvd on a remote host or a GCE instance.

    Args:
        remote_image_dir: The remote image directory.

    Returns:
        An object of report.LogFile.
    """
    return report.LogFile(
        remote_path.join(remote_image_dir, "fetcher_config.json"),
        constants.LOG_TYPE_CUTTLEFISH_LOG)


def _GetRemoteTombstone(runtime_dir, name_suffix):
    """Get log object for tombstones in a remote cuttlefish runtime directory.

    Args:
        runtime_dir: The path to the remote cuttlefish runtime directory.
        name_suffix: The string appended to the log name. It is used to
                     distinguish log files found in different runtime_dirs.

    Returns:
        A report.LogFile object.
    """
    return report.LogFile(remote_path.join(runtime_dir, "tombstones"),
                          constants.LOG_TYPE_DIR,
                          "tombstones-zip" + name_suffix)


def _GetLogType(file_name):
    """Determine log type by file name.

    Args:
        file_name: A file name.

    Returns:
        A string, one of the log types defined in constants.
        None if the file is not a log file.
    """
    if file_name == "kernel.log":
        return constants.LOG_TYPE_KERNEL_LOG
    if file_name == "logcat":
        return constants.LOG_TYPE_LOGCAT
    if file_name.endswith(".log") or file_name == "cuttlefish_config.json":
        return constants.LOG_TYPE_CUTTLEFISH_LOG
    return None


def FindRemoteLogs(ssh_obj, remote_dir, base_instance_num,
                   num_avds_per_instance):
    """Find log objects on a remote host or a GCE instance.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The remote base directory.
        base_instance_num: An integer or None, the instance number of the first
                           device.
        num_avds_per_instance: An integer or None, the number of devices.

    Returns:
        A list of report.LogFile objects.
    """
    runtime_dirs = _GetRemoteRuntimeDirs(
        ssh_obj, remote_dir,
        (base_instance_num or 1), (num_avds_per_instance or 1))
    logs = []
    for log_path in utils.FindRemoteFiles(ssh_obj, runtime_dirs):
        file_name = remote_path.basename(log_path)
        log_type = _GetLogType(file_name)
        if not log_type:
            continue
        base, ext = remote_path.splitext(file_name)
        # The index of the runtime_dir containing log_path.
        index_str = ""
        for index, runtime_dir in enumerate(runtime_dirs):
            if log_path.startswith(runtime_dir + remote_path.sep):
                index_str = "." + str(index) if index else ""
        log_name = ("full_gce_logcat" + index_str if file_name == "logcat" else
                    base + index_str + ext)

        logs.append(report.LogFile(log_path, log_type, log_name))

    logs.extend(_GetRemoteTombstone(runtime_dir,
                                    ("." + str(index) if index else ""))
                for index, runtime_dir in enumerate(runtime_dirs))
    return logs


def FindLocalLogs(runtime_dir, instance_num):
    """Find log objects in a local runtime directory.

    Args:
        runtime_dir: A string, the runtime directory path.
        instance_num: An integer, the instance number.

    Returns:
        A list of report.LogFile.
    """
    log_dir = _LOCAL_LOG_DIR_FORMAT % {"runtime_dir": runtime_dir,
                                       "num": instance_num}
    if not os.path.isdir(log_dir):
        log_dir = runtime_dir

    logs = []
    for parent_dir, _, file_names in os.walk(log_dir, followlinks=False):
        for file_name in file_names:
            log_path = os.path.join(parent_dir, file_name)
            log_type = _GetLogType(file_name)
            if os.path.islink(log_path) or not log_type:
                continue
            logs.append(report.LogFile(log_path, log_type))
    return logs

def FindLocalFetchLog(image_directory):
    """Find fetch.log file, if it exists.

    Args:
        image_directory: directory images were fetched to, if fetched

    Returns:
        None or a report.LogFile instance
    """
    fetch_log_path = os.path.join(image_directory, "fetch.log")
    if not os.path.isfile(fetch_log_path):
        return None

    return report.LogFile(fetch_log_path, constants.LOG_TYPE_CUTTLEFISH_LOG)

def GetOpenWrtInfoDict(ssh_obj, remote_dir):
    """Return the commands to connect to a remote OpenWrt console.

    Args:
        ssh_obj: An Ssh object.
        remote_dir: The remote base directory.

    Returns:
        A dict containing the OpenWrt info.
    """
    console_path = remote_path.join(remote_dir, "cuttlefish_runtime",
                                    "console")
    return {"ssh_command": ssh_obj.GetBaseCmd(constants.SSH_BIN),
            "screen_command": "screen " + console_path}


def GetRemoteBuildInfoDict(avd_spec):
    """Convert remote build infos to a dictionary for reporting.

    Args:
        avd_spec: An AvdSpec object containing the build infos.

    Returns:
        A dict containing the build infos.
    """
    build_info_dict = {}

    if hasattr(avd_spec, 'remote_image'):
        build_info_dict = {
            key: val for key, val in avd_spec.remote_image.items() if val}

    if hasattr(avd_spec, "kernel_build_info"):
        # kernel_target has a default value. If the user provides kernel_build_id
        # or kernel_branch, then convert kernel build info.
        if (avd_spec.kernel_build_info.get(constants.BUILD_ID) or
                avd_spec.kernel_build_info.get(constants.BUILD_BRANCH)):
            build_info_dict.update(
                {"kernel_" + key: val
                 for key, val in avd_spec.kernel_build_info.items() if val}
            )
    if hasattr(avd_spec, "system_build_info"):
        build_info_dict.update(
            {"system_" + key: val
             for key, val in avd_spec.system_build_info.items() if val}
        )
    if hasattr(avd_spec, "bootloader_build_info"):
        build_info_dict.update(
            {"bootloader_" + key: val
             for key, val in avd_spec.bootloader_build_info.items() if val}
        )
    if hasattr(avd_spec, "android_efi_loader_build_info"):
        build_info_dict.update(
            {"android_efi_loader_" + key: val
             for key, val in avd_spec.android_efi_loader_build_info.items() if val}
        )

    return build_info_dict


def GetMixBuildTargetFilename(build_target, build_id):
    """Get the mix build target filename.

    Args:
        build_id: String, Build id, e.g. "2263051", "P2804227"
        build_target: String, the build target, e.g. cf_x86_phone-userdebug

    Returns:
        String, a file name, e.g. "cf_x86_phone-target_files-2263051.zip"
    """
    return _DOWNLOAD_MIX_IMAGE_NAME.format(
        build_target=build_target.split('-')[0],
        build_id=build_id)


def FindMiscInfo(image_dir):
    """Find misc info in build output dir or extracted target files.

    Args:
        image_dir: The directory to search for misc info.

    Returns:
        image_dir if the directory structure looks like an output directory
        in build environment.
        image_dir/META if it looks like extracted target files.

    Raises:
        errors.CheckPathError if this function cannot find misc info.
    """
    misc_info_path = os.path.join(image_dir, _MISC_INFO_FILE_NAME)
    if os.path.isfile(misc_info_path):
        return misc_info_path
    misc_info_path = os.path.join(image_dir, _TARGET_FILES_META_DIR_NAME,
                                  _MISC_INFO_FILE_NAME)
    if os.path.isfile(misc_info_path):
        return misc_info_path
    raise errors.CheckPathError(
        f"Cannot find {_MISC_INFO_FILE_NAME} in {image_dir}. The "
        f"directory is expected to be an extracted target files zip or "
        f"{constants.ENV_ANDROID_PRODUCT_OUT}.")


def FindImageDir(image_dir):
    """Find images in build output dir or extracted target files.

    Args:
        image_dir: The directory to search for images.

    Returns:
        image_dir if the directory structure looks like an output directory
        in build environment.
        image_dir/IMAGES if it looks like extracted target files.

    Raises:
        errors.GetLocalImageError if this function cannot find any image.
    """
    if glob.glob(os.path.join(image_dir, "*.img")):
        return image_dir
    subdir = os.path.join(image_dir, _TARGET_FILES_IMAGES_DIR_NAME)
    if glob.glob(os.path.join(subdir, "*.img")):
        return subdir
    raise errors.GetLocalImageError(
        "Cannot find images in %s." % image_dir)


def RunOnArmMachine(ssh_obj):
    """Check if the AVD will be run on an ARM-based machine.

    Args:
        ssh_obj: An Ssh object.

    Returns:
        A boolean, whether the AVD will be run on an ARM-based machine.
    """
    cmd = "uname -m"
    cmd_output = ssh_obj.GetCmdOutput(cmd).strip()
    logger.debug("cmd: %s, cmd output: %s", cmd, cmd_output)
    return cmd_output == _ARM_MACHINE_TYPE


def FindVendorImages(image_dir):
    """Find vendor, vendor_dlkm, odm, and odm_dlkm image in build output dir.

    Args:
        image_dir: The directory to search for images.

    Returns:
        An object of VendorImagePaths.

    Raises:
        errors.GetLocalImageError if this function cannot find images.
    """
    image_dir = FindImageDir(image_dir)
    image_paths = []
    for image_name in _VENDOR_IMAGE_NAMES:
        image_path = os.path.join(image_dir, image_name)
        if not os.path.isfile(image_path):
            raise errors.GetLocalImageError(
                f"Cannot find {image_path} in {image_dir}.")
        image_paths.append(image_path)

    return VendorImagePaths(*image_paths)
