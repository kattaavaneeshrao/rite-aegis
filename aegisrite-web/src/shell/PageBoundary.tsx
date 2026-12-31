/* A page that fails while drawing shows what went wrong in its place, with the rail and top bar still there, instead
   of the whole console going blank. Moving to another page clears it. */

import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  /** Changes with the page, so another page starts clean. */
  page: string;
  children: ReactNode;
}

interface State {
  error: Error | null;
  page: string;
}

export class PageBoundary extends Component<Props, State> {
  state: State = { error: null, page: this.props.page };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    return props.page !== state.page ? { error: null, page: props.page } : null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("The page failed to draw", error, info.componentStack);
  }

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="panel">
        <div className="banner banner--bad">
          <div className="banner__body">
            <b>This page couldn't be shown.</b> {error.message}
            <br />
            <span className="hint">The rest of the console works; try another page, or reload this one.</span>
          </div>
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <button className="btn btn--sm" onClick={() => this.setState({ error: null })}>
            Try again
          </button>
        </div>
      </div>
    );
  }
}
