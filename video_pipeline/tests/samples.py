"""ffprobe output for the tests, trimmed to the keys the code reads."""

# An iPhone clip: HEVC, 10-bit HLG HDR, recorded upright, so the stream is
# landscape with a -90 degree display rotation. A variable average rate.
IPHONE_HDR_PORTRAIT = {
    "streams": [
        {
            "index": 0, "codec_type": "video", "codec_name": "hevc", "profile": "Main 10",
            "width": 1920, "height": 1080, "pix_fmt": "yuv420p10le",
            "color_transfer": "arib-std-b67", "r_frame_rate": "30/1", "avg_frame_rate": "18000/601",
            "duration": "12.016667", "disposition": {"attached_pic": 0},
            "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
        },
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "channel_layout": "stereo"},
        {"index": 2, "codec_type": "data", "codec_name": "none"},
    ],
    "format": {
        "format_name": "mov,mp4,m4a,3gp,3g2,mj2", "format_long_name": "QuickTime / MOV",
        "duration": "12.033333", "size": "35651584", "bit_rate": "23700000",
    },
}

# An editor's export: H.264 1080p at 29.97 fps, no audio track.
H264_EXPORT_NO_AUDIO = {
    "streams": [
        {
            "index": 0, "codec_type": "video", "codec_name": "h264", "profile": "High",
            "width": 1920, "height": 1080, "pix_fmt": "yuv420p", "bits_per_raw_sample": "8",
            "color_transfer": "bt709", "r_frame_rate": "30000/1001", "avg_frame_rate": "30000/1001",
            "disposition": {"attached_pic": 0},
        },
    ],
    "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "83.4", "size": "104857600"},
}

# ffprobe before 5.0 reported rotation as a tag.
OLD_FFPROBE_ROTATE_TAG = {
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720,
         "avg_frame_rate": "0/0", "r_frame_rate": "25/1", "tags": {"rotate": "90"}},
    ],
    "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "5.0"},
}

# An audio file with cover art: the only "video" stream is the picture.
AUDIO_WITH_COVER_ART = {
    "streams": [
        {"codec_type": "audio", "codec_name": "aac", "channels": 2},
        {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 600,
         "disposition": {"attached_pic": 1}},
    ],
    "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "200.0"},
}

# A PNG renamed to .mp4.
STILL_IMAGE = {
    "streams": [{"codec_type": "video", "codec_name": "png", "width": 800, "height": 600}],
    "format": {"format_name": "png_pipe"},
}
