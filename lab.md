sudo losetup -fP --show vm-test.img
sudo mount /dev/loop0p2 /mnt/iso
sudo umount /mnt/iso
sudo losetup -d /dev/loop0

```bash
# proxmox
# set serial on disk
qm set 106 --virtio0 pxmxpool01:vm-106-disk-3,iothread=1,size=60G,serial=MONSERIAL123
# set img
qm set 106 --args '-drive id=stick,if=none,format=raw,file=/var/lib/vz/images/106/vm-test.img -device usb-storage,drive=stick'
# upload image
mkdir /var/lib/vz/images/106
mv /mnt/pve/cephfs/template/iso/vm-test.img /var/lib/vz/images/106
# check
qm config 106
```

## rebuild code

uv tool install --reinstall . && sudo dark-instux build --distro almalinux --storage raid1-lvm --image vm-test.img --rebuild
