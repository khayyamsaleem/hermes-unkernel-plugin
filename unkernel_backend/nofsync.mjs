// Preloaded (node --import) into the host and every worker thread when a confined guest has a data
// disk. Node's permission model refuses fsync and fdatasync outright, whatever the allowlist, and the
// SDK's block device answers each guest flush with fdatasync, so ext4 could not even mount the disk.
// Here they succeed without syncing: guest writes still reach the host OS (the image is written with
// write(2)), and the plugin, which is not confined, fsyncs the image once the guest has shut down.
// What is given up is durability against a host power cut mid-session, not against a crash of the
// guest, of Node or of Hermes.
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";

if (typeof process.permission?.has === "function") {
	const done = (_fd, callback) => process.nextTick(callback, null);
	fs.fsyncSync = () => {};
	fs.fdatasyncSync = () => {};
	fs.fsync = done;
	fs.fdatasync = done;
	const handle = fs.promises.FileHandle?.prototype;
	if (handle) {
		handle.sync = async function () {};
		handle.datasync = async function () {};
	}
	syncBuiltinESMExports();
}
