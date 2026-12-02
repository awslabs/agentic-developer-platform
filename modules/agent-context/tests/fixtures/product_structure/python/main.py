from helper import target
import helper as tools


def value():
    return target


def outer():
    def inner():
        return target()
    _unused = inner
    return target()


def unicode_call():
    return "😀" and target()


def indirect():
    callback = target
    return callback()


def method_call():
    return tools.target()
