from io import BytesIO

from libarchive import custom_writer


def sevenzip_bytes(entries):
    output = BytesIO()
    with custom_writer(output.write, '7zip') as archive:
        for name, data in entries:
            archive.add_file_from_memory(name, len(data), data)
    return output.getvalue()