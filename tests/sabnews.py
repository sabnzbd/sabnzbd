#!/usr/bin/python3 -OO
# Copyright 2007-2026 by The SABnzbd-Team (sabnzbd.org)
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.

"""
tests.sabnews - Fake newsserver to use in end-to-end testing

Run sabnews.py -h for parameters!

"""

import argparse
import asyncio
import logging
import os
import re
import time

from random import randint
from typing import Optional

import sabctools

logging.getLogger().setLevel(logging.INFO)


# Expecting the following message-id:
# ARTICLE <file=folder/filename.mkv|part=4|start=5000|size=5000>\r\n
ARTICLE_INFO = re.compile(
    b"^(ARTICLE|BODY) (?P<message_id><file=(?P<file>.*)\\|part=(?P<part>\\d+)\\|start=(?P<start>\\d+)\\|size=(?P<size>\\d+)>)\\r\\n$",
    re.MULTILINE,
)
YENC_ESCAPE = [0x00, 0x0A, 0x0D, ord("="), ord(".")]


class NewsServerSession:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def run(self):
        self.writer.write(b"200 Welcome (SABNews)\r\n")
        await self.writer.drain()

        try:
            while not self.reader.at_eof():
                message = await self.reader.readuntil(b"\r\n")
                logging.debug("Data received: %s", message.strip())
                await self.handle_command(message)
        except (ConnectionResetError, asyncio.IncompleteReadError):
            logging.debug("Client closed connection")

    async def handle_command(self, message: bytes):
        """Handle basic NNTP commands, \r\n is already stripped."""
        if message.startswith(b"QUIT"):
            await self.close_connection()
            return

        if message.startswith((b"ARTICLE", b"BODY")):
            parsed_message = ARTICLE_INFO.search(message)
            await self.serve_article(parsed_message)
            return

        self.writer.write(b"500 Unknown command\r\n")
        await self.writer.drain()

    async def serve_article(self, parsed_message):
        # Check if we parsed everything
        try:
            message_id = parsed_message.group("message_id")
            file = parsed_message.group("file").decode("utf-8")
            file_base = os.path.basename(file)
            part = int(parsed_message.group("part"))
            start = int(parsed_message.group("start"))
            size = int(parsed_message.group("size"))
        except (AttributeError, ValueError):
            logging.warning("Can't parse article information")
            self.writer.write(b"430 No Such Article Found (bad message-id)\r\n")
            await self.writer.drain()
            return

        # Check if file exists
        if not os.path.exists(file):
            logging.warning("File not found: %s", file)
            self.writer.write(b"430 No Such Article Found (no file on disk)\r\n")
            await self.writer.drain()
            return

        # Check if sizes are valid
        file_size = os.path.getsize(file)
        if start + size > file_size:
            logging.warning("Invalid start/size attributes")
            self.writer.write(b"430 No Such Article Found (invalid start/size attributes)\r\n")
            await self.writer.drain()
            return

        logging.debug("Serving %s" % message_id)

        # File is found, send headers
        self.writer.write(b"222 0 %s\r\n" % message_id)
        self.writer.write(b"Message-ID: %s\r\n" % message_id)
        self.writer.write(b'Subject: "%s"\r\n\r\n' % file_base.encode("utf-8"))

        # Write yEnc headers
        self.writer.write(
            b"=ybegin part=%d line=128 size=%d name=%s\r\n" % (part, file_size, file_base.encode("utf-8"))
        )
        self.writer.write(b"=ypart begin=%d end=%d\r\n" % (start + 1, start + size))

        with open(file, "rb") as inp_file:
            inp_file.seek(start)
            inp_buffer = inp_file.read(size)

        # Encode data
        output_string, crc = sabctools.yenc_encode(inp_buffer)
        self.writer.write(output_string)

        # Write footer
        self.writer.write(b"\r\n=yend size=%d part=%d pcrc32=%08x\r\n" % (size, part, crc))
        self.writer.write(b".\r\n")
        await self.writer.drain()

    async def close_connection(self):
        logging.debug("Closing connection")
        self.writer.write(b"205 Connection closing\r\n")
        await self.writer.drain()
        self.writer.close()
        await self.writer.wait_closed()


async def connection_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    session = NewsServerSession(reader, writer)
    await session.run()


async def serve_sabnews(hostname, port):
    # Start server
    logging.info("Starting SABNews on %s:%d", hostname, port)

    server = await asyncio.start_server(connection_handler, hostname, port)
    async with server:
        await server.serve_forever()


def create_nzb(
    nzb_file: Optional[str] = None,
    nzb_dir: Optional[str] = None,
    metadata: Optional[dict[str, str]] = None,
    output_file: Optional[str] = None,
    article_size: int = 500000,
):
    """Create an NZB from a directory or a single file.
    Pass output_file to write it somewhere other than next to the input, so callers that
    share an input directory do not have to share the output file as well.
    """
    files_for_nzb = []
    default_output_file = ""

    # Either use directory or single file
    if nzb_dir:
        nzb_dir = os.path.normpath(nzb_dir)
        if not os.path.exists(nzb_dir) or not os.path.isdir(nzb_dir):
            raise NotADirectoryError("%s is not a valid directory" % nzb_dir)

        # List all files, but never an NZB: that is what we are creating here, so it is
        # either one we made earlier or one another test is busy with right now
        files_for_nzb = [os.path.join(nzb_dir, fl) for fl in os.listdir(nzb_dir)]
        files_for_nzb = [fl for fl in files_for_nzb if os.path.isfile(fl) and not fl.endswith(".nzb")]
        default_output_file = os.path.join(nzb_dir, os.path.basename(os.path.normpath(nzb_dir)) + ".nzb")

    if nzb_file:
        if not os.path.exists(nzb_file) or not os.path.isfile(nzb_file):
            raise FileNotFoundError("Cannot find %s or it is not a file" % nzb_file)
        files_for_nzb = [nzb_file]
        default_output_file = os.path.splitext(nzb_file)[0] + ".nzb"

    output_file = output_file or default_output_file

    if not files_for_nzb:
        raise RuntimeError("No files found to include in NZB")

    # Let's write a file!
    with open(output_file, "w", encoding="utf-8") as nzb:
        nzb.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        nzb.write('<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.0//EN" "http://www.newzbin.com/DTD/nzb/nzb-1.0.dtd">\n')
        nzb.write('<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">\n')

        if metadata:
            nzb.write("<head>\n")
            for meta_name, meta_value in metadata.items():
                nzb.write('<meta type="%s">%s</meta>\n' % (meta_name, meta_value))
            nzb.write("</head>\n")

        nzb_time = time.time() - randint(0, int(time.time() - 746863566))

        for fl in files_for_nzb:
            nzb.write('<file poster="SABNews" date="%d" subject="&quot;%s&quot;">\n' % (nzb_time, os.path.basename(fl)))
            nzb.write("<groups><group>alt.binaries.test</group></groups>\n")
            nzb.write("<segments>\n")

            # Create segments
            file_size = os.path.getsize(fl)
            for seg_nr, seg_start in enumerate(range(0, file_size, article_size), 1):
                segement_size = min(article_size, file_size - seg_start)
                nzb.write(
                    '<segment number="%d" bytes="%d">file=%s|part=%s|start=%d|size=%d</segment>\n'
                    % (seg_nr, segement_size, fl, seg_nr, seg_start, segement_size)
                )
            nzb.write("</segments>\n")
            nzb.write("</file>\n")
        nzb.write("</nzb>\n")

    logging.info("NZB saved to %s" % output_file)
    return output_file


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-s", help="Hostname", dest="hostname", default="127.0.0.1")
    parser.add_argument("-p", help="Port", dest="port", type=int, default=8888)
    parser.add_argument("--nzbfile", help="Create NZB of specified file", dest="nzb_file", metavar="FILE")
    parser.add_argument("--nzbdir", help="Create NZB for files in specified directory", dest="nzb_dir", metavar="DIR")

    args = parser.parse_args()

    # Serve if we are not creating NZB's
    if not args.nzb_file and not args.nzb_dir:
        asyncio.run(serve_sabnews(args.hostname, args.port))
    else:
        create_nzb(args.nzb_file, args.nzb_dir)


if __name__ == "__main__":
    main()
