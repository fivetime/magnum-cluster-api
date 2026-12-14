# NFS shares with client certificates

By default, the Manila CSI driver of a cluster admits clients to its NFS shares
by address. That does not protect a tenant if the NFS server sees the nodes of
several projects with the same address, for example behind SNAT.

If the Manila back end admits clients by TLS client certificate instead, list
its share types in the configuration of Magnum:

```ini
[manila_csi]
client_certificate_share_types = my-nfs-tls-type
```

Clusters then get one storage class per listed share type, named
`share-<type>-cert`, and no storage class for the other share types. Every node
gets its own private key, has Manila sign a certificate for the project of the
cluster and renews it on its own.

## Requirements

* Manila API version 2.100 and a back end that accepts access rules of type
  `cert`.
* Nodes with Linux 6.5 or later, or with the `xprtsec` mount option backported.
  Ubuntu 22.04 with its default kernel can't mount the volumes.
* The images `manila-csi-plugin` and `nfs-tlshd` from
  `client_certificate_image_repository` with the tag
  `client_certificate_image_tag`. The label `manila_csi_plugin_tag` is not used.

## Existing clusters

The option takes effect for an existing cluster when it is upgraded. Its former
storage classes of the Manila CSI driver are kept, because volumes may refer to
them.

## What to know

* The certificate stands for the project. Clusters of the same project can
  mount each other's shares.
* Volumes can be written to by pods that don't run as root if they set
  `fsGroup`.
* While `tlshd` is not running on a node, a lost connection to the NFS server
  can't be restored and I/O fails. Its daemon set therefore starts the new pod
  before it stops the old one.
