// Unpack the binary npm installed for this platform (argv[2]: the install directory) to <directory>/grok.
'use strict';
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const { pipeline } = require('stream/promises');

const dir = process.argv[2];
const source = path.join(dir, 'node_modules', '@xai-official', `grok-${process.platform}-${process.arch}`, 'bin', 'grok.br');
const dest = path.join(dir, 'grok');

pipeline(fs.createReadStream(source), zlib.createBrotliDecompress(), fs.createWriteStream(`${dest}.tmp`, { mode: 0o755 }))
  .then(() => fs.renameSync(`${dest}.tmp`, dest))
  .catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
