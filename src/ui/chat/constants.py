"""Konstanta tampilan dan perilaku UI chat."""
SIDEBAR_MIN_WIDTH = 180
SIDEBAR_MAX_WIDTH = 400
SIDEBAR_DEFAULT_WIDTH = 250
BUBBLE_MAX_WIDTH_RATIO = 0.75
GROUP_GAP_SECONDS = 5 * 60  # jeda >5 menit dari pengirim sama = grup bubble baru
ACCEPT_STALL_SECONDS = 30   # setelah "Terima", batas menunggu pengirim mulai mengirim data

# Jenis target yang punya banyak penerima (nama pengirim selalu ditampilkan).
MULTI_TARGET_KINDS = ("group", "broadcast_all", "broadcast_custom")

# Kotak ketik tumbuh ke atas mengikuti isi sampai batas ini (px), setelah itu di-scroll.
INPUT_MIN_HEIGHT = 44
INPUT_MAX_HEIGHT = 110
INPUT_FONT_BOOST_PT = 1.5  # tambahan ukuran font kotak ketik (pt)
INPUT_BAR_PADDING = 28   # tinggi bar input = tinggi kotak ketik + nilai ini

# Panel emoji di bawah kotak ketik.
EMOJI_COLUMNS = 8
EMOJIS = ("\U0001F600", "\U0001F602", "\u2764\ufe0f", "\U0001F44D",
          "\U0001F389", "\U0001F622", "\U0001F62E", "\U0001F525")