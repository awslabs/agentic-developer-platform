import {target} from "./helper";
import * as tools from "./helper";

export function value() { return target; }

export function outer() {
    function inner() { return target(); }
    const unused = inner;
    return target();
}

export function over(input: string): string;
export function over(input: number): number;
export function over(input: string | number): string | number { return input; }

const emoji = "😀"; export function parse() { return target(); }

export function indirect() {
    const callback = target;
    return callback();
}

export function methodCall() { return tools.target(); }
export function useOver() { return over(1); }
