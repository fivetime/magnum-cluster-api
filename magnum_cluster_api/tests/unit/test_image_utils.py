# Copyright (c) 2023 VEXXHOST, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import glob
import os
import uuid
from importlib import resources as importlib_resources

import pytest
import yaml

from magnum_cluster_api import image_utils, resources


@pytest.mark.parametrize(
    "glob_path",
    [
        "calico/*.yaml",
        "csi/*.yaml",
    ],
)
def test_update_manifest_images(glob_path):
    manifests_path = str(importlib_resources.files("magnum_cluster_api") / "manifests")
    repository = "quay.io/test"

    cluster_uuid = str(uuid.uuid4())

    for manifest_file in glob.glob(os.path.join(manifests_path, glob_path)):
        data = image_utils.update_manifest_images(
            cluster_uuid,
            manifest_file,
            repository=repository,
        )

        for doc in yaml.safe_load_all(data):
            if doc["kind"] in ("DaemonSet", "Deployment"):
                for init_container in doc["spec"]["template"]["spec"].get(
                    "initContainers", []
                ):
                    assert init_container["image"].startswith(repository)
                for container in doc["spec"]["template"]["spec"]["containers"]:
                    assert container["image"].startswith(repository)


def _default_calico_manifest():
    manifests = importlib_resources.files("magnum_cluster_api") / "manifests"
    return manifests, image_utils.update_manifest_images(
        str(uuid.uuid4()), str(manifests / "calico" / f"{resources.CALICO_TAG}.yaml")
    )


def test_calico_images_are_in_the_list_for_node_images():
    """The node images have the images of this list preloaded."""
    manifests, data = _default_calico_manifest()
    images = set()
    for doc in yaml.safe_load_all(data):
        if doc["kind"] in ("DaemonSet", "Deployment"):
            spec = doc["spec"]["template"]["spec"]
            for container in spec.get("initContainers", []) + spec["containers"]:
                images.add(container["image"])

    listed = (manifests / "cni-images.txt").read_text().splitlines()
    assert sorted(images) == [i for i in listed if i.startswith("quay.io/calico/")]


def test_default_calico_manifest_fits_in_a_secret():
    """A Secret has at most 1 MiB, and the manifest shares it with other files."""
    _, data = _default_calico_manifest()
    assert len(data.encode()) < 900 * 1024
