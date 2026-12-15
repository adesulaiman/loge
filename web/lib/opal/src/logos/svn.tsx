import type { IconProps } from "@opal/types";
const SvgSvn = ({ size, ...props }: IconProps) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 52 52"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    {...props}
  >
    <circle cx="26" cy="26" r="21" fill="#809CC9" />
    <path
      d="M17 32.5c1.3 1.1 3.1 1.8 5 1.8 2.2 0 3.4-.9 3.4-2.1 0-1.4-1.3-1.9-3.7-2.6-3.1-.9-5.4-2.1-5.4-5.2 0-3.1 2.7-5.1 6.4-5.1 2.2 0 4 .6 5.3 1.5l-1.4 3a7.4 7.4 0 0 0-3.9-1.2c-1.6 0-2.5.7-2.5 1.7 0 1.2 1.2 1.6 3.6 2.4 3.2 1 5.5 2.3 5.5 5.3 0 3.3-2.8 5.4-6.9 5.4-2.7 0-5-.8-6.6-2.1l2.2-2.8Z"
      fill="#FFFFFF"
    />
  </svg>
);
export default SvgSvn;
