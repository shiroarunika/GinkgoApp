#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

#define CAPTURE_CAPSULE "ginkgo.call_audio.capture"

typedef enum {
    PCM_INT16,
    PCM_INT32,
    PCM_UINT8,
    PCM_FLOAT
} SampleFormat;

typedef struct {
    int input_rate;
    int output_rate;
    int channels;
    SampleFormat format;
    size_t sample_bytes;
    size_t input_bytes;
    size_t frame_bytes;
    size_t input_used;
    size_t frame_used;
    unsigned char *input;
    unsigned char *frame;
    int duration;
    double weighted;
} Capture;

static void free_capture(Capture *capture)
{
    if (capture == NULL) {
        return;
    }
    PyMem_Free(capture->input);
    PyMem_Free(capture->frame);
    PyMem_Free(capture);
}

static void destroy_capture(PyObject *capsule)
{
    Capture *capture = (Capture *)PyCapsule_GetPointer(capsule, CAPTURE_CAPSULE);
    if (capture == NULL) {
        PyErr_Clear();
        return;
    }
    free_capture(capture);
}

static PyObject *new_capture(PyObject *self, PyObject *args)
{
    int input_rate, channels, output_rate, frame_bytes;
    const char *format_name;
    SampleFormat format;
    size_t sample_bytes;
    if (!PyArg_ParseTuple(args, "iisii", &input_rate, &channels, &format_name, &output_rate, &frame_bytes)) {
        return NULL;
    }
    if (strcmp(format_name, "Int16") == 0) {
        format = PCM_INT16;
        sample_bytes = 2;
    } else if (strcmp(format_name, "Int32") == 0) {
        format = PCM_INT32;
        sample_bytes = 4;
    } else if (strcmp(format_name, "UInt8") == 0) {
        format = PCM_UINT8;
        sample_bytes = 1;
    } else if (strcmp(format_name, "Float") == 0) {
        format = PCM_FLOAT;
        sample_bytes = 4;
    } else {
        PyErr_SetString(PyExc_ValueError, "Unsupported microphone sample format");
        return NULL;
    }
    if (input_rate <= 0 || input_rate > 384000 || output_rate <= 0 || output_rate > 384000 ||
        channels <= 0 || (size_t)channels > SIZE_MAX / sample_bytes ||
        frame_bytes <= 0 || frame_bytes % 2 != 0) {
        PyErr_SetString(PyExc_ValueError, "Invalid capture format or frame length");
        return NULL;
    }
    Capture *capture = PyMem_Calloc(1, sizeof(*capture));
    if (capture == NULL) {
        return PyErr_NoMemory();
    }
    capture->input_rate = input_rate;
    capture->output_rate = output_rate;
    capture->channels = channels;
    capture->format = format;
    capture->sample_bytes = sample_bytes;
    capture->input_bytes = (size_t)channels * sample_bytes;
    capture->frame_bytes = (size_t)frame_bytes;
    capture->input = PyMem_Malloc(capture->input_bytes);
    capture->frame = PyMem_Malloc(capture->frame_bytes);
    if (capture->input == NULL || capture->frame == NULL) {
        free_capture(capture);
        return PyErr_NoMemory();
    }
    PyObject *capsule = PyCapsule_New(capture, CAPTURE_CAPSULE, destroy_capture);
    if (capsule == NULL) {
        free_capture(capture);
    }
    return capsule;
}

static double read_sample(const unsigned char *data, SampleFormat format)
{
    switch (format) {
        case PCM_INT16: {
            int16_t value;
            memcpy(&value, data, sizeof(value));
            return value;
        }
        case PCM_INT32: {
            int32_t value;
            memcpy(&value, data, sizeof(value));
            return value / 65536.0;
        }
        case PCM_UINT8:
            return ((int)*data - 128) * 256;
        case PCM_FLOAT: {
            float value;
            memcpy(&value, data, sizeof(value));
            return isfinite(value) ? value * 32768.0 : 0.0;
        }
    }
    return 0.0;
}

static double volume_factor(int volume)
{
    return volume <= 0 ? 0.0 : (volume >= 200 ? 2.0 : volume / 100.0);
}

static int16_t clip_sample(double value)
{
    if (value < -32768.0) {
        return -32768;
    }
    if (value > 32767.0) {
        return 32767;
    }
    return (int16_t)value;
}

static int16_t quantize(double value)
{
    if (value <= -32768.0 || value >= 32767.0) {
        return clip_sample(value);
    }
    int lower = (int)floor(value);
    double fraction = value - lower;
    return (int16_t)(lower + (fraction > 0.5 || (fraction == 0.5 && lower % 2 != 0)));
}

static int append_frame_sample(Capture *capture, PyObject *frames, int16_t sample)
{
    memcpy(capture->frame + capture->frame_used, &sample, sizeof(sample));
    size_t next_used = capture->frame_used + sizeof(sample);
    if (next_used < capture->frame_bytes) {
        capture->frame_used = next_used;
        return 0;
    }
    PyObject *frame = PyBytes_FromStringAndSize((const char *)capture->frame, (Py_ssize_t)capture->frame_bytes);
    if (frame == NULL) {
        return -1;
    }
    int status = PyList_Append(frames, frame);
    Py_DECREF(frame);
    if (status == 0) {
        capture->frame_used = 0;
    }
    return status;
}

static int process_input(Capture *capture, const unsigned char *data, double gain, PyObject *frames)
{
    double mono = 0.0;
    for (int channel = 0; channel < capture->channels; ++channel) {
        mono += read_sample(data + (size_t)channel * capture->sample_bytes, capture->format);
    }
    mono /= capture->channels;

    if (capture->input_rate == capture->output_rate) {
        return append_frame_sample(capture, frames, clip_sample(quantize(mono) * gain));
    }

    /* Integer time units keep the resampling phase exact across input blocks. */
    int remaining = capture->output_rate;
    while (remaining > 0) {
        int needed = capture->input_rate - capture->duration;
        int span = remaining < needed ? remaining : needed;
        capture->weighted += mono * span;
        capture->duration += span;
        remaining -= span;
        if (capture->duration == capture->input_rate) {
            int16_t sample = quantize(capture->weighted / capture->input_rate);
            capture->duration = 0;
            capture->weighted = 0.0;
            if (append_frame_sample(capture, frames, clip_sample(sample * gain)) < 0) {
                return -1;
            }
        }
    }
    return 0;
}

static PyObject *capture_frames(PyObject *self, PyObject *args)
{
    PyObject *capsule;
    const char *raw;
    Py_ssize_t length;
    int volume;
    if (!PyArg_ParseTuple(args, "Oy#i", &capsule, &raw, &length, &volume)) {
        return NULL;
    }
    Capture *capture = PyCapsule_GetPointer(capsule, CAPTURE_CAPSULE);
    if (capture == NULL) {
        return NULL;
    }
    PyObject *frames = PyList_New(0);
    if (frames == NULL) {
        return NULL;
    }
    const unsigned char *data = (const unsigned char *)raw;
    size_t remaining = (size_t)length;
    double gain = volume_factor(volume);

    while (remaining > 0) {
        if (capture->input_used == 0 && remaining >= capture->input_bytes) {
            if (process_input(capture, data, gain, frames) < 0) {
                Py_DECREF(frames);
                return NULL;
            }
            data += capture->input_bytes;
            remaining -= capture->input_bytes;
            continue;
        }

        size_t needed = capture->input_bytes - capture->input_used;
        size_t count = remaining < needed ? remaining : needed;
        memcpy(capture->input + capture->input_used, data, count);
        capture->input_used += count;
        data += count;
        remaining -= count;
        if (capture->input_used == capture->input_bytes) {
            capture->input_used = 0;
            if (process_input(capture, capture->input, gain, frames) < 0) {
                Py_DECREF(frames);
                return NULL;
            }
        }
    }
    return frames;
}

static PyObject *scale_pcm(PyObject *self, PyObject *args)
{
    const char *raw;
    Py_ssize_t length;
    int volume;
    if (!PyArg_ParseTuple(args, "y#i", &raw, &length, &volume)) {
        return NULL;
    }
    length -= length % 2;
    PyObject *result = PyBytes_FromStringAndSize(NULL, length);
    if (result == NULL) {
        return NULL;
    }
    char *output = PyBytes_AS_STRING(result);
    double gain = volume_factor(volume);
    for (Py_ssize_t offset = 0; offset < length; offset += 2) {
        int16_t sample;
        memcpy(&sample, raw + offset, sizeof(sample));
        sample = clip_sample(sample * gain);
        memcpy(output + offset, &sample, sizeof(sample));
    }
    return result;
}

static PyMethodDef methods[] = {
    {"new_capture", new_capture, METH_VARARGS, "Create a native microphone frame processor."},
    {"capture_frames", capture_frames, METH_VARARGS, "Convert input into complete call frames."},
    {"scale_pcm", scale_pcm, METH_VARARGS, "Scale speaker PCM samples."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    .m_name = "_call_audio_native",
    .m_size = -1,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__call_audio_native(void)
{
    return PyModule_Create(&module);
}
